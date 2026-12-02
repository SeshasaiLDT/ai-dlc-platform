"""Spans, sinks and the instrumentation points that join one task into one trace (AIDLC-64).

Spans carry identifiers, timing, a status and a small allowlisted set of scalar attributes.
They never carry prompts, tool arguments, outputs, error messages, endpoints or credentials:
there is no field for them and unknown attributes are dropped.
"""

import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import (
    AgentContext,
    ContractModel,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
)

from .ids import attempt_span_id, execution_span_id, span_id

SpanKind = Literal["api", "execution", "step", "a2a", "tool", "model", "event"]
SpanStatus = Literal["ok", "error", "uncertain", "cancelled"]
AttributeValue = str | int | float | bool

# The only attributes a span may carry. Adding a key here is a reviewed decision.
ATTRIBUTE_KEYS = frozenset(
    {
        "operation",
        "http_status",
        "capability",
        "agent_id",
        "step_id",
        "attempt",
        "outcome",
        "state",
        "cancellation",
        "remote_task_id",
        "call_id",
        "retry_eligible",
        "mode",
        "tool",
        "model_role",
        "plan_id",
        "steps",
        "event",
        "revision",
    }
)
MAX_ATTRIBUTE_CHARS = 256
_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def safe_code(value: object) -> str | None:
    """Error *codes* are stable identifiers. Anything else (a message, a URL) is dropped."""
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def safe_attributes(attributes: Mapping[str, object] | None) -> dict[str, AttributeValue]:
    safe: dict[str, AttributeValue] = {}
    for key, value in (attributes or {}).items():
        if key not in ATTRIBUTE_KEYS or value is None:
            continue
        if isinstance(value, bool | int | float):
            safe[key] = value
        elif isinstance(value, str):
            safe[key] = value[:MAX_ATTRIBUTE_CHARS]
    return safe


class Span(ContractModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    trace_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    span_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    parent_span_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    kind: SpanKind
    start: datetime
    end: datetime
    status: SpanStatus = "ok"
    error_code: str | None = None
    initiative_id: str | None = None
    correlation_id: str | None = None
    request_id: str | None = None
    # The durable execution (the A2A session) this span belongs to, when there is one.
    execution_id: str | None = None
    # The step-level task ID the platform assigned; it also travels on the A2A wire.
    task_id: str | None = None
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid(self):
        if self.start.tzinfo is None or self.end.tzinfo is None or self.end < self.start:
            raise ValueError("spans need aware, ordered timestamps")
        if set(self.attributes) - ATTRIBUTE_KEYS:
            raise ValueError("attribute not allowlisted")
        return self

    @property
    def duration_ms(self) -> int:
        return int((self.end - self.start).total_seconds() * 1000)


class SpanSink(Protocol):
    def record(self, span: Span) -> None:
        """Idempotent by `span_id`: the same span may be delivered more than once."""


class InMemorySpanSink:
    def __init__(self):
        self.spans: list[Span] = []

    def record(self, span: Span) -> None:
        self.spans.append(span)


def _status(result: ExecutionResult) -> tuple[SpanStatus, str | None]:
    if result.status == ExecutionStatus.SUCCEEDED:
        return "ok", None
    code = safe_code(result.error.code) if result.error else None
    if result.status == ExecutionStatus.CANCELLED:
        return "cancelled", code
    return "error", code or "failed"


class Tracer:
    """Fans spans out to sinks. Telemetry never fails the work it describes."""

    def __init__(self, *sinks: SpanSink, clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.sinks, self.clock = sinks, clock
        self.dropped = 0

    def now(self) -> datetime:
        return self.clock().astimezone(UTC)

    def emit(self, **fields) -> Span | None:
        try:
            fields["attributes"] = safe_attributes(fields.get("attributes"))
            fields["error_code"] = safe_code(fields.get("error_code"))
            span = Span(**fields)
        except Exception:
            self.dropped += 1
            return None
        for sink in self.sinks:
            try:
                sink.record(span)
            except Exception:
                self.dropped += 1
        return span

    # -- agent-side calls -----------------------------------------------------------------

    async def call(
        self,
        name: str,
        kind: SpanKind,
        context: AgentContext,
        attributes: Mapping[str, object],
        invoke: Callable[[], Awaitable[ExecutionResult]],
    ) -> ExecutionResult:
        """Time one tool or model call and attribute its latency and outcome to the trace."""
        start, status, code = self.now(), "error", "interrupted"
        try:
            result = await invoke()
            status, code = _status(result)
            return result
        finally:
            parent = context.metadata.get("parent_span_id")
            self.emit(
                trace_id=context.trace_id,
                span_id=uuid4().hex[:16],
                parent_span_id=parent if isinstance(parent, str) else None,
                name=name,
                kind=kind,
                start=start,
                end=max(start, self.now()),
                status=status,
                error_code=code,
                initiative_id=context.initiative_id,
                correlation_id=context.correlation_id,
                request_id=context.request_id,
                execution_id=context.session_id,
                task_id=context.task_id,
                attributes=attributes,
            )

    # -- orchestrator dispatch ------------------------------------------------------------

    def dispatch(self, lineage, request, start, outcome, *, mode: str) -> None:
        """One A2A call (send, reconcile or cancel) made by `Orchestrator.dispatch`."""
        result = outcome.result if outcome is not None else None
        status, code = _status(result) if result is not None else ("error", "interrupted")
        metadata = (result.metadata or {}) if result is not None else {}
        self.emit(
            trace_id=lineage.trace_id,
            span_id=uuid4().hex[:16],
            parent_span_id=getattr(lineage, "parent_span_id", None),
            name="a2a.dispatch",
            kind="a2a",
            start=start.astimezone(UTC),
            end=max(start.astimezone(UTC), self.now()),
            status=status,
            error_code=code,
            initiative_id=request.initiative_id,
            correlation_id=lineage.correlation_id,
            request_id=lineage.request_id,
            execution_id=lineage.session_id,
            task_id=lineage.task_id,
            attributes={
                "capability": request.capability.value,
                "agent_id": outcome.agent_id if outcome is not None else None,
                "remote_task_id": metadata.get("remote_task_id"),
                "mode": mode,
            },
        )


_STEP_STATUS: dict[str, SpanStatus] = {
    "succeeded": "ok",
    "failed": "error",
    "blocked": "error",
    "uncertain": "uncertain",
    "cancelled": "cancelled",
}
_EXECUTION_STATUS: dict[str, SpanStatus] = {
    "succeeded": "ok",
    "failed": "error",
    "partial": "error",
    "uncertain": "uncertain",
    "cancelled": "cancelled",
}


class ExecutionTraceObserver:
    """Turns persisted execution transitions into spans.

    Everything except the wall-clock start of a resume pass is read from the committed
    record, so any worker, in any process, emits the same spans for the same transition.
    """

    def __init__(self, tracer: Tracer, *, max_open_passes: int = 1024):
        self.tracer, self._max = tracer, max_open_passes
        self._passes: OrderedDict[tuple[str, str], tuple[str, datetime]] = OrderedDict()

    def _common(self, record) -> dict:
        return {
            "trace_id": record.trace_id,
            "initiative_id": record.initiative_id,
            "correlation_id": record.correlation_id,
            "request_id": record.request_id,
            "execution_id": record.execution_id,
        }

    def execution_admitted(self, record, created: bool) -> None:
        # The root. Zero duration: it marks admission; progress is in its children.
        self.tracer.emit(
            **self._common(record),
            span_id=execution_span_id(record.trace_id, record.execution_id),
            name="execution.admitted",
            kind="execution",
            start=record.created_at,
            end=record.created_at,
            attributes={"plan_id": record.plan_id, "steps": len(record.steps), "state": "queued"},
        )

    def execution_saved(self, before, after) -> None:
        root = execution_span_id(after.trace_id, after.execution_id)
        parent = root
        if after.claim_token is not None:
            key = (after.execution_id, after.claim_token)
            if key not in self._passes:
                # Derived from the revision the pass started at, not from the fencing token.
                self._passes[key] = (
                    span_id(after.trace_id, "resume", after.execution_id, after.revision),
                    after.updated_at,
                )
                while len(self._passes) > self._max:
                    self._passes.popitem(last=False)
            parent = self._passes[key][0]
        elif before.claim_token is not None:
            opened = self._passes.pop((after.execution_id, before.claim_token), None)
            pass_id, start = opened or (
                span_id(after.trace_id, "resume", after.execution_id, after.revision),
                before.updated_at,
            )
            parent = pass_id
        self._steps(before, after, parent)
        if after.claim_token is None and before.claim_token is not None:
            self.tracer.emit(
                **self._common(after),
                span_id=pass_id,
                parent_span_id=root,
                name="execution.resume",
                kind="execution",
                start=min(start, after.updated_at),
                end=after.updated_at,
                status=_EXECUTION_STATUS.get(after.state, "ok"),
                attributes={
                    "state": after.state,
                    "cancellation": after.cancellation,
                    "revision": after.revision,
                },
            )

    def execution_cancel_requested(self, before, after) -> None:
        if after.cancel_requested and not before.cancel_requested:
            self.tracer.emit(
                **self._common(after),
                span_id=span_id(after.trace_id, "cancel", after.execution_id),
                parent_span_id=execution_span_id(after.trace_id, after.execution_id),
                name="execution.cancel_requested",
                kind="event",
                start=after.updated_at,
                end=after.updated_at,
                attributes={"state": after.state, "cancellation": after.cancellation},
            )

    def _steps(self, before, after, parent: str) -> None:
        for old, new in zip(before.steps, after.steps, strict=False):
            if old == new:
                continue
            common = {**self._common(after), "task_id": new.task_id}
            result = new.result
            code = result.error.code if result is not None and result.error else None
            capability = result.capability.value if result is not None else None
            last = new.attempts[-1] if new.attempts else None
            prior = (
                old.attempts[len(new.attempts) - 1]
                if last is not None and len(old.attempts) >= len(new.attempts)
                else None
            )
            if (
                last is not None
                and last.outcome != "active"
                and (prior is None or prior.outcome == "active")
            ):
                self.tracer.emit(
                    **common,
                    span_id=attempt_span_id(after.trace_id, new.task_id, last.number),
                    parent_span_id=parent,
                    name="step.attempt",
                    kind="step",
                    start=last.started_at,
                    end=max(last.started_at, last.finished_at or after.updated_at),
                    status=_STEP_STATUS.get(last.outcome, "error"),
                    error_code=code,
                    attributes={
                        "step_id": new.step_id,
                        "attempt": last.number,
                        "capability": capability,
                        "agent_id": last.agent_id,
                        "remote_task_id": last.remote_task_id,
                        "call_id": last.call_id,
                        "outcome": last.outcome,
                        "retry_eligible": last.retry_eligible,
                    },
                )
            elif last is not None and prior is not None and prior.outcome != last.outcome:
                # An uncertain attempt whose real outcome was learned from the remote task.
                at = last.finished_at or after.updated_at
                self.tracer.emit(
                    **common,
                    span_id=span_id(after.trace_id, "reconcile", new.task_id, last.number),
                    parent_span_id=attempt_span_id(after.trace_id, new.task_id, last.number),
                    name="step.reconcile",
                    kind="step",
                    start=at,
                    end=at,
                    status=_STEP_STATUS.get(last.outcome, "error"),
                    error_code=code,
                    attributes={
                        "step_id": new.step_id,
                        "attempt": last.number,
                        "outcome": last.outcome,
                        "remote_task_id": last.remote_task_id,
                    },
                )
            elif new.state != old.state and new.state in {"blocked", "failed", "cancelled"}:
                # Decided without a dispatch: dependency failure, deadline, budget, cancel.
                self.tracer.emit(
                    **common,
                    span_id=span_id(after.trace_id, "step", new.task_id, new.state, after.revision),
                    parent_span_id=parent,
                    name=f"step.{new.state}",
                    kind="step",
                    start=after.updated_at,
                    end=after.updated_at,
                    status=_STEP_STATUS[new.state],
                    error_code=code,
                    attributes={"step_id": new.step_id, "state": new.state},
                )


class TracedToolProvider:
    """Wraps any harness ToolProvider (the MCP client, the Gateway provider)."""

    def __init__(self, inner, tracer: Tracer):
        self._inner, self._tracer = inner, tracer

    async def list_tools(self, *, context: AgentContext):
        return await self._inner.list_tools(context=context)

    async def invoke_tool(
        self, name: str, request: Invocation, *, context: AgentContext
    ) -> ExecutionResult:
        return await self._tracer.call(
            "tool.invoke",
            "tool",
            context,
            {"tool": name},
            lambda: self._inner.invoke_tool(name, request, context=context),
        )


class TracedModelProvider:
    """Wraps any harness ModelProvider (the governed model client)."""

    def __init__(self, inner, tracer: Tracer):
        self._inner, self._tracer = inner, tracer

    async def invoke_model(
        self, role: str, request: Invocation, *, context: AgentContext
    ) -> ExecutionResult:
        return await self._tracer.call(
            "model.invoke",
            "model",
            context,
            {"model_role": role},
            lambda: self._inner.invoke_model(role, request, context=context),
        )


class TracingTelemetry:
    """Harness TelemetryProvider: named events and error codes become trace events."""

    def __init__(self, tracer: Tracer):
        self._tracer = tracer

    def _event(self, context: AgentContext, event: str, *, error_code: str | None = None) -> None:
        now = self._tracer.now()
        parent = context.metadata.get("parent_span_id")
        self._tracer.emit(
            trace_id=context.trace_id,
            span_id=uuid4().hex[:16],
            parent_span_id=parent if isinstance(parent, str) else None,
            name="event",
            kind="event",
            start=now,
            end=now,
            status="error" if error_code else "ok",
            error_code=error_code,
            initiative_id=context.initiative_id,
            correlation_id=context.correlation_id,
            request_id=context.request_id,
            execution_id=context.session_id,
            task_id=context.task_id,
            attributes={"event": event},
        )

    def record_event(self, name: str, *, context: AgentContext) -> None:
        if safe_code(name):
            self._event(context, name)

    def record_metric(self, name: str, value: float, *, context: AgentContext) -> None:
        return None  # metrics have their own pipeline (AIDLC-65)

    def record_error(self, error: ExecutionError, *, context: AgentContext) -> None:
        self._event(context, "error", error_code=safe_code(error.code) or "error")
