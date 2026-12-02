"""Common lifecycle for the capability agents: validate, configure, bound, run, report.

Concrete agents supply only what differs: their prompt, tool catalog, draft model and how the
draft becomes the capability's output. Identity, authorization, limits, evidence, source honesty,
lineage and error shapes are handled here once.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

from pydantic import JsonValue, ValidationError

from ai_dlc.application.agent_harness import (
    AgentContext,
    ContextAssembler,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
    ModelProvider,
    ResilientExecutor,
    TelemetryProvider,
    ToolProvider,
)
from ai_dlc.domain.identity import Capability

from .catalog import CONTRACTS
from .contracts import (
    CapabilityInput,
    CapabilityOutput,
    Evidence,
    IterationSummary,
    Lineage,
    SourceStatus,
    Uncertainty,
)
from .drafts import DRAFT_FOR, Draft
from .engine import BoundedEngine, EngineSpec, FinalCheck, LoopOutcome
from .governed_io import GovernedIO
from .limits import LimitOverrideError, LoopGovernor, resolve_limits
from .settings import CapabilitySettingsProvider, InitiativeCapabilitySettings
from .tools import TOOLS

MAX_TASK_CHARS = 12000
_LIMIT_KINDS = (
    "reasoning_steps",
    "tool_calls",
    "repair_attempts",
    "review_rounds",
    "repeated_call",
)


@dataclass(frozen=True)
class Bound:
    """Per-invocation collaborators, bound to the trusted context by the deployment."""

    tools: ToolProvider
    model: ModelProvider
    # The trusted initiative profile and revision the tools were bound with.
    profile: Any = None
    initiative_revision: int | None = None
    # Anything else a specific agent needs (artifact reader, workspace control, approvals ...).
    extras: Any = None


@dataclass(frozen=True)
class AgentServices:
    bind: Callable[[AgentContext], Bound]
    assembler: ContextAssembler
    executor: ResilientExecutor
    settings: CapabilitySettingsProvider
    telemetry: TelemetryProvider | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    agent_version: str = "1.0.0"
    # The initiative's review-round ceiling lookup (trusted). None: the agent setting applies.
    review_ceiling: Callable[[AgentContext], int | None] = lambda _: None
    # Finite wait for each mandatory runtime operation outside the model loop.
    io_timeout_seconds: float = 30.0


@dataclass
class Prepared:
    seed: tuple[tuple[Evidence, str], ...] = ()
    notes: str = ""
    review_round: int = 0
    failure: ExecutionResult | None = None
    # A per-invocation model (for example one bound to trusted reviewer-independence constraints).
    model: ModelProvider | None = None


def failure(
    context: AgentContext,
    code: str,
    message: str | None = None,
    *,
    status: ExecutionStatus = ExecutionStatus.FAILED,
    details: dict[str, JsonValue] | None = None,
) -> ExecutionResult:
    return ExecutionResult(
        status=status,
        request_id=context.request_id,
        correlation_id=context.correlation_id,
        trace_id=context.trace_id,
        error=ExecutionError(code=code, message=message or code.replace("_", " "), details=details),
    )


def _uncertainty_reason(status: str) -> str:
    return "source_denied" if status == "denied" else "source_unavailable"


class CapabilityAgent:
    """Implements the harness ``AgentLifecycle``. All capabilities are injected."""

    capability: ClassVar[Capability]
    system_prompt: ClassVar[str]
    tool_names: ClassVar[tuple[str, ...]]
    # Runtime-only operations (not offered to the model) the capability performs itself.
    runtime_io: ClassVar[tuple[str, ...]] = ()

    def __init__(self, services: AgentServices) -> None:
        self.services = services
        self.contract = CONTRACTS[self.capability]

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    # -- hooks concrete agents may override ------------------------------------------------

    def task_text(
        self,
        parsed: CapabilityInput,
        settings: InitiativeCapabilitySettings,
        context: AgentContext,
    ) -> str:
        data = parsed.model_dump(mode="json", exclude={"limits", "contract_version"})
        text = json.dumps(data, sort_keys=True)
        if len(text) > MAX_TASK_CHARS:
            text = text[:MAX_TASK_CHARS] + " ...[truncated]"
        hint = (
            f"\nDeployment hint: {settings.knowledge_query_hint}"
            if settings.knowledge_query_hint
            else ""
        )
        scopes = context.authorization.allowed_scopes
        authorized = {
            "jira_projects": sorted(scopes.jira_projects),
            "servicenow_scopes": sorted(scopes.servicenow_scopes),
            "repositories": sorted(scopes.repository_ids),
            "knowledge_sources": sorted(scopes.knowledge_source_ids),
        }
        return (
            f"Capability: {self.capability.value}. Request (reported by the requester, "
            f"unverified):\n{text}{hint}\nLogical sources you are authorized to name: "
            f"{json.dumps(authorized, sort_keys=True)}"
        )

    def partial_fields(self) -> dict[str, Any]:
        """Capability-specific fields a partial result must still state."""
        return {}

    def reserved_io(self, parsed: CapabilityInput) -> int:
        """Tool-budget share withheld from the model loop for mandatory runtime operations."""
        return 0

    async def prepare(
        self,
        parsed: CapabilityInput,
        context: AgentContext,
        bound: Bound,
        governor: LoopGovernor,
        io: GovernedIO,
    ) -> Prepared:
        return Prepared()

    async def conclude(
        self,
        parsed: CapabilityInput,
        context: AgentContext,
        bound: Bound,
        outcome: LoopOutcome,
        output: CapabilityOutput,
        io: GovernedIO,
    ) -> CapabilityOutput | ExecutionResult:
        """Last chance to add runtime-observed facts (diff, checks) before the result is built."""
        return output

    def review_round_start(self, parsed: CapabilityInput) -> int:
        return 0

    def tools_for(self, parsed: CapabilityInput) -> tuple[str, ...]:
        return self.tool_names

    def check_draft(
        self,
        draft: Draft,
        outcome: LoopOutcome,
        context: AgentContext,
        parsed: CapabilityInput,
    ) -> tuple[str, ...]:
        """Capability-specific checks on a draft, as problems to send back to the model."""
        return ()

    # -- lifecycle -------------------------------------------------------------------------

    async def execute(self, request: Invocation, *, context: AgentContext) -> ExecutionResult:
        self._emit(f"capability.{self.capability.value}.started", context)
        try:
            parsed = self.contract.input_model.model_validate(request.input)
        except ValidationError as error:
            version = any(item["loc"] == ("contract_version",) for item in error.errors())
            return self._fail(
                context,
                "unsupported_contract_version" if version else "invalid_request",
                details={
                    "fields": sorted({".".join(map(str, e["loc"])) for e in error.errors()})[:10]
                },
            )
        settings = self.services.settings.get(context.initiative_id)
        if settings is None:
            return self._fail(context, "configuration_missing")
        policy = settings.policy(self.capability)
        try:
            limits = resolve_limits(
                policy.limits,
                parsed.limits,
                review_ceiling=self.services.review_ceiling(context),
            )
        except LimitOverrideError as error:
            return self._fail(context, "limit_override_rejected", details={"field": str(error)})
        reserved = self.reserved_io(parsed)
        if limits.max_tool_calls < reserved:
            # Required evidence collection cannot fit: refuse before anything is written.
            return self._fail(
                context,
                "tool_budget_insufficient",
                details={"required": reserved, "max_tool_calls": limits.max_tool_calls},
            )
        governor = LoopGovernor(
            limits,
            context,
            clock=self.services.clock,
            review_round=self.review_round_start(parsed),
            reserve_tools=reserved,
        )
        try:
            bound = self.services.bind(context)
        except Exception:
            return self._fail(context, "authorization_failed")
        allowed = frozenset(
            self.tools_for(parsed)
            if policy.allowed_tools is None
            else set(self.tools_for(parsed)) & set(policy.allowed_tools)
        )
        io_allowed = frozenset(
            self.runtime_io
            if policy.allowed_tools is None
            else set(self.runtime_io) & set(policy.allowed_tools)
        )
        io = GovernedIO(
            tools=bound.tools,
            executor=self.services.executor,
            governor=governor,
            context=context,
            allowed=io_allowed,
            timeout_seconds=self.services.io_timeout_seconds,
        )
        prepared = await self.prepare(parsed, context, bound, governor, io)
        if prepared.failure is not None:
            return prepared.failure
        engine = BoundedEngine(
            model=prepared.model or bound.model,
            tools=bound.tools,
            assembler=self.services.assembler,
            executor=self.services.executor,
            telemetry=self.services.telemetry,
            clock=self.services.clock,
        )

        def finalize(payload: dict[str, JsonValue], outcome: LoopOutcome) -> FinalCheck:
            return self._finalize(payload, outcome, parsed, context, settings, governor)

        spec = EngineSpec(
            capability=self.capability.value,
            system_prompt=self.system_prompt,
            task_text=self.task_text(parsed, settings, context) + prepared.notes,
            tool_names=tuple(sorted(allowed)),
            role=policy.model_role or self.contract.model_role,
            output_schema=DRAFT_FOR[self.contract.output_model].model_json_schema(),
            finalize=finalize,
            denied_sources=self._unauthorized(parsed, context),
            seed=prepared.seed,
        )
        outcome = await engine.run(
            spec, context=context, settings=settings, governor=governor, allowed=allowed
        )
        result = await self._result(parsed, context, bound, settings, governor, outcome, io)
        self._report(result, governor, context)
        return result

    # -- results ---------------------------------------------------------------------------

    def _finalize(self, payload, outcome, parsed, context, settings, governor) -> FinalCheck:
        draft_model = DRAFT_FOR[self.contract.output_model]
        try:
            draft = draft_model.model_validate(payload)
        except ValidationError as error:
            return FinalCheck(problems=_problems(error))
        known = {item.evidence_id for item in outcome.ledger}
        cited = {ref for group in _cited(draft) for ref in group}
        unknown = sorted(cited - known)
        if unknown:
            return FinalCheck(
                problems=(
                    f"unknown evidence IDs {unknown[:5]}; valid IDs: {sorted(known) or 'none yet'}",
                )
            )
        problems = self.check_draft(draft, outcome, context, parsed)
        if problems:
            return FinalCheck(problems=problems)
        try:
            self._assemble(draft, outcome, context, settings, governor)
        except ValidationError as error:
            return FinalCheck(problems=_problems(error))
        return FinalCheck(value=draft)

    def _assemble(
        self,
        draft: Draft | None,
        outcome: LoopOutcome,
        context: AgentContext,
        settings: InitiativeCapabilitySettings,
        governor: LoopGovernor,
        *,
        partial_reason: str | None = None,
    ) -> CapabilityOutput:
        sources = tuple(outcome.sources.values())
        runtime_uncertainty = [
            Uncertainty(
                statement=(
                    f"{item.source_type} source {item.source_id} was "
                    f"{item.status.replace('_', ' ')}."
                ),
                reason=_uncertainty_reason(item.status),
            )
            for item in sources
            if item.status in ("denied", "unavailable", "not_configured")
        ]
        if outcome.discovery_failed:
            runtime_uncertainty.append(
                Uncertainty(
                    statement="Governed tool discovery was unavailable; no source was consulted.",
                    reason="source_unavailable",
                )
            )
        fields: dict[str, Any] = draft.model_dump() if draft is not None else self.partial_fields()
        summary = fields.pop("summary", None) or "Stopped before completion."
        own = [Uncertainty.model_validate(item) for item in fields.pop("uncertainties", [])]
        substance = draft is not None and draft.has_substance()
        status = (
            "partial" if partial_reason else "completed" if substance else "insufficient_evidence"
        )
        if status == "insufficient_evidence" and not own:
            own.append(
                Uncertainty(
                    statement="The available evidence did not support a conclusion.",
                    reason="insufficient",
                )
            )
        return self.contract.output_model.model_validate(
            {
                **fields,
                "capability": self.capability,
                "outcome": status,
                "summary": summary,
                "partial_reason": partial_reason,
                "evidence": [item.model_dump() for item in outcome.ledger],
                "sources": [item.model_dump() for item in sources],
                "uncertainties": [
                    item.model_dump() if isinstance(item, Uncertainty) else item
                    for item in (*own, *runtime_uncertainty)
                ][:50],
                "iterations": governor.summary().model_dump(),
                "lineage": self._lineage(context, settings).model_dump(),
                **self.extra_output_fields(),
            }
        )

    def extra_output_fields(self) -> dict[str, Any]:
        return {}

    def _lineage(self, context: AgentContext, settings: InitiativeCapabilitySettings) -> Lineage:
        return Lineage(
            initiative_id=context.initiative_id,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            session_id=context.session_id,
            task_id=context.task_id,
            agent_id=self.contract.agent_id,
            agent_version=self.services.agent_version,
            environment_class=settings.environment_class,
        )

    async def _result(
        self, parsed, context, bound, settings, governor, outcome, io
    ) -> ExecutionResult:
        details = self._details(outcome, governor)
        if outcome.final is not None:
            output = self._assemble(outcome.final, outcome, context, settings, governor)
            return await self._success(parsed, context, bound, outcome, output, io)
        if outcome.error is not None:
            return failure(
                context,
                outcome.error.code,
                outcome.error.message,
                details={"iterations": details["iterations"]},
            )
        kind = outcome.stop
        if kind == "cancelled":
            return failure(context, "cancelled", status=ExecutionStatus.CANCELLED, details=details)
        if kind == "deadline":
            return failure(
                context, "deadline_exceeded", status=ExecutionStatus.TIMED_OUT, details=details
            )
        if kind in _LIMIT_KINDS and outcome.ledger:
            reason = f"{kind.replace('_', ' ')} limit reached"
            output = self._assemble(
                None, outcome, context, settings, governor, partial_reason=reason
            )
            return await self._success(parsed, context, bound, outcome, output, io)
        return failure(
            context, "iteration_limit_exhausted", details={**details, "limit": str(kind)}
        )

    async def _success(self, parsed, context, bound, outcome, output, io) -> ExecutionResult:
        concluded = await self.conclude(parsed, context, bound, outcome, output, io)
        if isinstance(concluded, ExecutionResult):
            return concluded
        # Operations performed during conclusion count too: report the governor's final totals.
        concluded = concluded.model_copy(update={"iterations": io.governor.summary()})
        return ExecutionResult(
            status=ExecutionStatus.SUCCEEDED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            output=concluded.model_dump(mode="json"),
            metadata={
                "citations": [
                    {
                        "source_id": f"{item.source_type}:{item.source_id}"[:256],
                        "citation": item.locator,
                        "sha256": item.content_sha256,
                    }
                    for item in concluded.evidence
                ],
                "capability": self.capability.value,
                "agent_version": self.services.agent_version,
                "contract_version": concluded.contract_version,
                "outcome": concluded.outcome,
            },
        )

    @staticmethod
    def _details(outcome: LoopOutcome, governor: LoopGovernor) -> dict[str, JsonValue]:
        """Useful partial evidence for a run that ended without an output."""
        return {
            "iterations": governor.summary().model_dump(mode="json"),
            "partial_evidence": [item.model_dump(mode="json") for item in outcome.ledger[:100]],
            "sources": [item.model_dump(mode="json") for item in outcome.sources.values()],
        }

    def _unauthorized(
        self, parsed: CapabilityInput, context: AgentContext
    ) -> tuple[SourceStatus, ...]:
        scopes = context.authorization.allowed_scopes
        found: list[SourceStatus] = []

        def deny(kind: str, name: str) -> None:
            found.append(
                SourceStatus(
                    source_type=kind,  # type: ignore[arg-type]
                    source_id=name,
                    status="denied",
                    error_code="out_of_scope",
                )
            )

        refs = parsed.references
        for key in refs.jira_issues:
            if key.rsplit("-", 1)[0] not in scopes.jira_projects:
                deny("jira", key)
        for name in refs.knowledge_sources:
            if name not in scopes.knowledge_source_ids:
                deny("knowledge", name)
        for name in refs.repositories:
            if name not in scopes.repository_ids:
                deny("repository", name)
        return tuple(found)

    def stopped_result(self, context, io, outcome) -> ExecutionResult:
        """The result for a run interrupted (cancelled, deadline) during preparation/conclusion."""
        details = self._details(outcome, io.governor)
        if io.stopped == "cancelled":
            return failure(context, "cancelled", status=ExecutionStatus.CANCELLED, details=details)
        return failure(
            context, "deadline_exceeded", status=ExecutionStatus.TIMED_OUT, details=details
        )

    def _fail(self, context, code, *, details=None) -> ExecutionResult:
        self._emit(f"capability.{self.capability.value}.failed", context)
        return failure(context, code, details=details)

    # -- telemetry (names and counts only) -------------------------------------------------

    def _emit(self, name: str, context: AgentContext, value: float | None = None) -> None:
        telemetry = self.services.telemetry
        if telemetry is None:
            return
        try:
            if value is None:
                telemetry.record_event(name, context=context)
            else:
                telemetry.record_metric(name, value, context=context)
        except Exception:  # noqa: S110 - telemetry never changes the result
            pass

    def _report(self, result: ExecutionResult, governor: LoopGovernor, context: AgentContext):
        prefix = f"capability.{self.capability.value}"
        outcome = (result.output or {}).get("outcome") if result.output else None
        self._emit(
            f"{prefix}.{outcome if result.status is ExecutionStatus.SUCCEEDED else 'failed'}",
            context,
        )
        self._emit("capability.reasoning_steps", context, governor.reasoning_steps)
        self._emit("capability.tool_calls", context, governor.tool_calls)
        self._emit("capability.repair_attempts", context, governor.repair_attempts)
        if governor.exhausted is not None:
            self._emit(f"capability.limit_exhausted.{governor.exhausted}", context)
            self._emit("capability.limit_exhausted", context, 1)
        telemetry = self.services.telemetry
        if telemetry is not None and result.error is not None:
            try:
                telemetry.record_error(result.error, context=context)
            except Exception:  # noqa: S110
                pass


def _fields(error: ValidationError) -> list[JsonValue]:
    return sorted({".".join(map(str, e["loc"])) for e in error.errors()})[:10]


def _problems(error: ValidationError) -> tuple[str, ...]:
    return tuple(
        f"{'.'.join(map(str, item['loc']))}: {item['msg'][:120]}" for item in error.errors()[:5]
    )


def _cited(draft: Draft) -> list[tuple[str, ...]]:
    groups: list[tuple[str, ...]] = []
    for name in type(draft).model_fields:
        value = getattr(draft, name)
        for item in value if isinstance(value, tuple) else (value,):
            cited = getattr(item, "evidence_ids", None)
            if isinstance(cited, tuple):
                groups.append(cited)
    return groups


__all__ = [
    "AgentServices",
    "Bound",
    "CapabilityAgent",
    "IterationSummary",
    "Prepared",
    "TOOLS",
    "failure",
]
