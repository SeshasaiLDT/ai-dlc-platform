"""Platform metrics: a fixed catalog, bounded labels, and counting from committed state.

Rules (AIDLC-65):
- Only cataloged metrics with their declared labels are emitted.
- A label is never a user, principal, task, execution, trace or free-text value.
- Label values are bounded per metric; overflow collapses into ``_other``.
- Execution and step metrics are counted from committed transitions, exactly once each.
- Every failure is classified as platform, dependency or caller.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import RLock
from typing import Literal, Protocol

from ai_dlc.application.agent_registry.readiness import ReadinessPolicy, eligibility_reasons

from .transitions import pass_ended, step_transitions

Kind = Literal["counter", "histogram", "gauge"]
Unit = Literal["Count", "Milliseconds", "None"]
NAMESPACE = "AIDLC/Platform"

# -- failure domain -------------------------------------------------------------------------

DOMAIN_NONE, PLATFORM, DEPENDENCY, CALLER, UNCLASSIFIED = (
    "none",
    "platform",
    "dependency",
    "caller",
    "unclassified",
)
_DEPENDENCY_CODES = frozenset(
    {
        # remote agents and their transport
        "agent_not_found",
        "ambiguous_agent",
        "remote_unavailable",
        "remote_timeout",
        "remote_rejected",
        "remote_execution_failed",
        "remote_task_pending",
        "remote_cancelled",
        "protocol_error",
        "unsupported_a2a_method",
        "invalid_output",
        "deadline_exceeded",
        "dependency_failed",
        # tools and models behind the Gateway / model governance
        "provider_execution_failed",
        "provider_unavailable",
        "tool_timeout",
        "deployment_unavailable",
        "model_unavailable",
        "error",
    }
)
_CALLER_CODES = frozenset(
    {
        "authorization_failed",
        "authentication_failed",
        "invalid_request",
        "invalid_plan",
        "invalid_execution",
        "invalid_body",
        "invalid_cursor",
        "plan_conflict",
        "plan_required",
        "execution_required",
        "conflict",
        "stale_revision",
        "cancelled",
        "denied",
        "approval_required",
        "delegation_budget_exceeded",
        "model_budget_exhausted",
        "model_quota_exhausted",
        "not_found",
        "lineage_invalid",
        "design_not_approved",
        "self_approval_denied",
        "already_approved",
    }
)
_PLATFORM_CODES = frozenset(
    {
        "interrupted",
        "internal_error",
        "execution_conflict",
        "plan_persistence_failed",
        "publish_conflict",
        "audit_unavailable",
        "failed",
    }
)


def failure_domain(code: str | None, *, ok: bool = False) -> str:
    """Who has to act. Unknown codes stay ``unclassified``; they are not guessed."""
    if ok:
        return DOMAIN_NONE
    if not isinstance(code, str) or not code:
        return UNCLASSIFIED
    if code in _PLATFORM_CODES or code.endswith(
        ("_storage_failed", "_not_configured", "_body_unavailable", "_store_unavailable")
    ):
        return PLATFORM
    # Exact dependency codes first: `agent_not_found` and `invalid_output` describe a remote
    # agent, not a caller mistake, whatever their spelling suggests.
    if code in _DEPENDENCY_CODES:
        return DEPENDENCY
    if code in _CALLER_CODES or code.endswith("_not_found") or code.startswith("invalid_"):
        return CALLER
    return UNCLASSIFIED


# -- catalog --------------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricDefinition:
    name: str
    kind: Kind
    unit: Unit
    labels: tuple[str, ...]
    description: str

    @property
    def dimension_sets(self) -> tuple[tuple[str, ...], ...]:
        """Published per initiative and as a platform roll-up without the initiative."""
        if "initiative" not in self.labels:
            return (self.labels,)
        return (self.labels, tuple(label for label in self.labels if label != "initiative"))


def _m(name, kind, unit, labels, description):
    return MetricDefinition(name, kind, unit, tuple(labels), description)


CATALOG: dict[str, MetricDefinition] = {
    d.name: d
    for d in (
        # task success
        _m("task.executions.admitted", "counter", "Count", ["initiative"],
           "Executions durably admitted."),
        _m("task.executions.finished", "counter", "Count", ["initiative", "outcome"],
           "Executions that reached a terminal state (succeeded, cancelled)."),
        _m("task.execution.passes", "counter", "Count", ["initiative", "outcome"],
           "Resume passes by the state they left the execution in."),
        _m("task.executions.uncertain", "counter", "Count", ["initiative"],
           "Executions that entered `uncertain` and need reconciliation."),
        _m("task.execution.duration_ms", "histogram", "Milliseconds", ["initiative", "outcome"],
           "Admission to terminal state, from persisted timestamps."),
        _m("step.attempts", "counter", "Count",
           ["initiative", "capability", "outcome", "failure_domain"],
           "Step attempts by first recorded outcome."),
        _m("step.attempt.duration_ms", "histogram", "Milliseconds",
           ["initiative", "capability", "outcome"], "Persisted attempt duration."),
        _m("step.retries", "counter", "Count", ["initiative", "capability"],
           "Attempts after the first."),
        _m("step.reconciliations", "counter", "Count", ["initiative", "capability", "outcome"],
           "Uncertain attempts whose outcome was later learned."),
        _m("step.decided_without_dispatch", "counter", "Count", ["initiative", "outcome"],
           "Steps blocked, failed or cancelled without a dispatch."),
        # latency and dependency calls
        _m("api.requests", "counter", "Count", ["operation", "status_class", "failure_domain"],
           "Authenticated API invocations."),
        _m("api.request.duration_ms", "histogram", "Milliseconds", ["operation"],
           "API handling time."),
        _m("a2a.dispatches", "counter", "Count",
           ["initiative", "capability", "outcome", "failure_domain"], "A2A calls to agents."),
        _m("a2a.dispatch.duration_ms", "histogram", "Milliseconds", ["initiative", "capability"],
           "A2A call time."),
        # tools
        _m("tool.invocations", "counter", "Count",
           ["initiative", "tool", "outcome", "failure_domain"], "Tool calls made by agents."),
        _m("tool.duration_ms", "histogram", "Milliseconds", ["initiative", "tool"],
           "Tool call time."),
        _m("gateway.tool.calls", "counter", "Count",
           ["initiative", "tool", "outcome", "failure_domain"], "Tool calls seen by the Gateway."),
        _m("gateway.tool.duration_ms", "histogram", "Milliseconds", ["initiative", "tool"],
           "Gateway handling time."),
        # model usage and cost indicators
        _m("model.calls", "counter", "Count",
           ["initiative", "model_role", "outcome", "failure_domain"], "Model calls by role."),
        _m("model.call.duration_ms", "histogram", "Milliseconds", ["initiative", "model_role"],
           "Model call time."),
        _m("model.invocations", "counter", "Count", ["initiative"],
           "Model invocations with recorded usage."),
        _m("model.tokens.input", "counter", "Count", ["initiative"], "Input tokens."),
        _m("model.tokens.output", "counter", "Count", ["initiative"], "Output tokens."),
        _m("model.cost.recorded", "counter", "None", ["initiative"],
           "Recorded cost in the governance currency. An indicator, not a bill."),
        _m("model.cost.estimated", "counter", "None", ["initiative"],
           "Estimated cost reserved at admission."),
        _m("model.budget.utilization", "gauge", "None", ["initiative"],
           "Budget utilization, 0..1 and above."),
        _m("model.budget.exhausted", "counter", "Count", ["initiative"], "Budget blocks."),
        _m("model.quota.exhausted", "counter", "Count", ["initiative"], "Quota blocks."),
        _m("model.accounting.unknown", "counter", "Count", ["initiative"],
           "Invocations whose usage or cost could not be determined."),
        # capability agents (counts only; never prompts, outputs or source content)
        _m("capability.reasoning_steps", "counter", "Count", ["initiative"],
           "Model reasoning steps used by capability agent runs."),
        _m("capability.tool_calls", "counter", "Count", ["initiative"],
           "Governed tool calls made by capability agent runs."),
        _m("capability.repair_attempts", "counter", "Count", ["initiative"],
           "Structured-output repair attempts in capability agent runs."),
        _m("capability.limit_exhausted", "counter", "Count", ["initiative"],
           "Capability agent runs stopped by an iteration, time or review limit."),
        # knowledge retrieval (counts, codes and milliseconds; never a question or a chunk)
        _m("knowledge.retrievals", "counter", "Count",
           ["initiative", "mode", "outcome", "failure_domain"],
           "Knowledge retrievals by mode (semantic, hybrid, hybrid_rerank) and outcome "
           "(ok, degraded, failed)."),
        _m("knowledge.retrieval.stage.duration_ms", "histogram", "Milliseconds",
           ["initiative", "stage"],
           "Time in one retrieval stage: semantic, lexical, fuse, rerank, total."),
        _m("knowledge.retrieval.candidates", "histogram", "Count", ["initiative", "stage"],
           "Chunks leaving a stage: semantic, lexical, fused, rerank_input, returned."),
        _m("knowledge.retrieval.degraded", "counter", "Count", ["initiative", "reason"],
           "Retrievals answered without a stage, by reason (a search leg unavailable or "
           "timed out, the reranker unavailable, timed out, invalid or out of budget)."),
        # agent health
        _m("agents.registered", "gauge", "Count", ["status"],
           "Registered agents by last reported health status (or `disabled`), however old "
           "the observation. Not a readiness signal."),
        _m("capability.agents.ready", "gauge", "Count", ["capability"],
           "Agents the registry readiness policy would dispatch this capability to now "
           "(enabled, allowed health status, fresh observation, compatible versions), "
           "before any principal's permission grants. Zero means nobody can be served."),
        # approval wait
        _m("approval.decisions", "counter", "Count", ["initiative", "outcome"],
           "Approvals decided."),
        _m("approval.wait_ms", "histogram", "Milliseconds", ["initiative", "outcome"],
           "Request to decision, from the persisted approval."),
        _m("approval.pending", "gauge", "Count", ["initiative"], "Approvals awaiting a decision."),
        _m("approval.pending.oldest_age_ms", "gauge", "Milliseconds", ["initiative"],
           "Age of the oldest pending approval."),
        # one roll-up of every classified failure, for alerting
        _m("failures", "counter", "Count", ["source", "failure_domain"],
           "Failed operations by where they were observed (api, step, a2a, tool, model, "
           "gateway) and who has to act."),
        # the telemetry pipeline itself
        _m("telemetry.dropped", "gauge", "Count", ["source"],
           "Spans, metric points or observer callbacks that could not be produced."),
    )
}  # fmt: skip

LABEL_LIMITS = {"initiative": 500, "tool": 200, "operation": 100}
DEFAULT_LABEL_LIMIT = 50
OTHER, INVALID, UNKNOWN = "_other", "_invalid", "unknown"
_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


@dataclass(frozen=True)
class MetricPoint:
    name: str
    kind: Kind
    unit: Unit
    value: float
    labels: dict[str, str]
    timestamp: datetime


class MetricSink(Protocol):
    def emit(self, point: MetricPoint) -> None: ...


class Metrics:
    """The only way to emit. Enforces the catalog and bounds label cardinality."""

    def failure(self, source: str, domain: str) -> None:
        if domain != DOMAIN_NONE:
            self.record("failures", source=source, failure_domain=domain)

    def __init__(
        self,
        *sinks: MetricSink,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        catalog: Mapping[str, MetricDefinition] = CATALOG,
    ):
        self.sinks, self.clock, self.catalog = sinks, clock, catalog
        self.dropped = 0
        self._seen: dict[tuple[str, str], set[str]] = {}
        self._lock = RLock()

    def _label(self, metric: str, key: str, value: object) -> str:
        if value is None:
            return UNKNOWN
        text = value if isinstance(value, str) else str(value).lower()
        if _VALUE.fullmatch(text) is None:
            return INVALID
        with self._lock:
            seen = self._seen.setdefault((metric, key), set())
            if text in seen:
                return text
            if len(seen) >= LABEL_LIMITS.get(key, DEFAULT_LABEL_LIMIT):
                return OTHER
            seen.add(text)
            return text

    def record(self, name: str, value: float = 1.0, **labels: object) -> None:
        definition = self.catalog.get(name)
        if definition is None or isinstance(value, bool) or not isinstance(value, int | float):
            self.dropped += 1
            return
        if value != value or value in (float("inf"), float("-inf")):
            self.dropped += 1
            return
        if definition.kind == "counter" and value < 0:
            self.dropped += 1
            return
        # Undeclared labels are discarded; declared ones always have a value.
        point = MetricPoint(
            name=name,
            kind=definition.kind,
            unit=definition.unit,
            value=float(value),
            labels={key: self._label(name, key, labels.get(key)) for key in definition.labels},
            timestamp=self.clock().astimezone(UTC),
        )
        for sink in self.sinks:
            try:
                sink.emit(point)
            except Exception:
                self.dropped += 1


# -- sinks ----------------------------------------------------------------------------------


@dataclass
class Series:
    name: str
    kind: Kind
    unit: Unit
    labels: dict[str, str]
    count: int = 0
    total: float = 0.0
    minimum: float | None = None
    maximum: float | None = None
    last: float = 0.0


@dataclass
class InMemoryMetricSink:
    """Process-local aggregation for tests, local runs and the initiative metrics view."""

    max_series: int = 10_000
    series: dict[tuple, Series] = field(default_factory=dict)
    overflow: int = 0
    _lock: RLock = field(default_factory=RLock, repr=False)

    def emit(self, point: MetricPoint) -> None:
        key = (point.name, tuple(sorted(point.labels.items())))
        with self._lock:
            item = self.series.get(key)
            if item is None:
                if len(self.series) >= self.max_series:
                    self.overflow += 1
                    return
                item = self.series[key] = Series(
                    point.name, point.kind, point.unit, dict(point.labels)
                )
            item.count += 1
            item.total += point.value
            item.last = point.value
            item.minimum = point.value if item.minimum is None else min(item.minimum, point.value)
            item.maximum = point.value if item.maximum is None else max(item.maximum, point.value)

    def read(self, *, initiative_id: str | None = None) -> tuple[Series, ...]:
        with self._lock:
            return tuple(
                s
                for s in self.series.values()
                if initiative_id is None or s.labels.get("initiative") == initiative_id
            )

    def value(self, name: str, **labels: str) -> float:
        """Sum of a counter (or last value of a gauge) over the matching series."""
        total = 0.0
        for item in self.read():
            if item.name == name and all(item.labels.get(k) == v for k, v in labels.items()):
                total += item.last if item.kind == "gauge" else item.total
        return total


class EmfMetricSink:
    """CloudWatch Embedded Metric Format: one JSON log line per point.

    The runtime's log agent turns these lines into CloudWatch metrics; this class makes no
    AWS call. Each line declares the per-initiative and the roll-up dimension sets.
    """

    def __init__(self, write: Callable[[str], None], *, namespace: str = NAMESPACE):
        self._write, self._namespace = write, namespace

    def emit(self, point: MetricPoint) -> None:
        import json

        definition = CATALOG[point.name]
        line = {
            "_aws": {
                "Timestamp": int(point.timestamp.timestamp() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": self._namespace,
                        "Dimensions": [list(keys) for keys in definition.dimension_sets],
                        "Metrics": [{"Name": point.name, "Unit": point.unit}],
                    }
                ],
            },
            **point.labels,
            point.name: point.value,
        }
        self._write(json.dumps(line, sort_keys=True, separators=(",", ":")))


# -- instrumentation ------------------------------------------------------------------------


def _ms(start: datetime, end: datetime) -> float:
    return max(0.0, (end - start).total_seconds() * 1000)


class ExecutionMetricsObserver:
    """RecoveryService observer. Called once per committed save, so nothing double counts."""

    def __init__(self, metrics: Metrics):
        self.metrics = metrics

    def execution_admitted(self, record, created: bool) -> None:
        if created:  # an idempotent repeat is the same execution
            self.metrics.record("task.executions.admitted", initiative=record.initiative_id)

    def execution_saved(self, before, after) -> None:
        m, initiative = self.metrics, after.initiative_id
        if pass_ended(before, after):
            m.record("task.execution.passes", initiative=initiative, outcome=after.state)
        if after.state != before.state:
            if after.state in {"succeeded", "cancelled"}:
                m.record("task.executions.finished", initiative=initiative, outcome=after.state)
                m.record(
                    "task.execution.duration_ms",
                    _ms(after.created_at, after.updated_at),
                    initiative=initiative,
                    outcome=after.state,
                )
            elif after.state == "uncertain":
                m.record("task.executions.uncertain", initiative=initiative)
        for kind, step, attempt in step_transitions(before, after):
            result = step.result
            capability = result.capability.value if result is not None else None
            code = result.error.code if result is not None and result.error else None
            if kind == "attempt":
                domain = (
                    failure_domain(code, ok=attempt.outcome == "succeeded")
                    if attempt.outcome in {"succeeded", "failed"}
                    else DOMAIN_NONE
                    if attempt.outcome == "cancelled"
                    else DEPENDENCY  # uncertain: the remote outcome is unknown
                )
                m.record(
                    "step.attempts",
                    initiative=initiative,
                    capability=capability,
                    outcome=attempt.outcome,
                    failure_domain=domain,
                )
                m.failure("step", domain)
                if attempt.finished_at is not None:
                    m.record(
                        "step.attempt.duration_ms",
                        _ms(attempt.started_at, attempt.finished_at),
                        initiative=initiative,
                        capability=capability,
                        outcome=attempt.outcome,
                    )
                if attempt.number > 1:
                    m.record("step.retries", initiative=initiative, capability=capability)
            elif kind == "reconcile":
                m.record(
                    "step.reconciliations",
                    initiative=initiative,
                    capability=capability,
                    outcome=attempt.outcome,
                )
            else:
                m.record("step.decided_without_dispatch", initiative=initiative, outcome=step.state)


class SpanMetricsSink:
    """SpanSink: API, A2A, tool and model spans become counts and latency."""

    _CALLS = {
        "a2a.dispatch": ("a2a.dispatches", "a2a.dispatch.duration_ms", "capability"),
        "tool.invoke": ("tool.invocations", "tool.duration_ms", "tool"),
        "model.invoke": ("model.calls", "model.call.duration_ms", "model_role"),
    }

    def __init__(self, metrics: Metrics):
        self.metrics = metrics

    def record(self, span) -> None:
        ok = span.status == "ok"
        domain = (
            DOMAIN_NONE if ok or span.status == "cancelled" else failure_domain(span.error_code)
        )
        if span.name == "api.request":
            status = span.attributes.get("http_status")
            operation = span.attributes.get("operation")
            self.metrics.record(
                "api.requests",
                operation=operation,
                status_class=f"{status // 100}xx" if isinstance(status, int) else None,
                failure_domain=domain,
            )
            self.metrics.record("api.request.duration_ms", span.duration_ms, operation=operation)
            self.metrics.failure("api", domain)
            return
        call = self._CALLS.get(span.name)
        if call is None:
            return
        counter, histogram, label = call
        subject = {label: span.attributes.get(label)}
        self.metrics.record(
            counter,
            initiative=span.initiative_id,
            outcome=span.status,
            failure_domain=domain,
            **subject,
        )
        self.metrics.record(histogram, span.duration_ms, initiative=span.initiative_id, **subject)
        self.metrics.failure(span.kind, domain)


class GatewayMetricsSink:
    """GatewayTelemetrySink: tool outcomes as the Gateway saw them."""

    _DOMAIN = {"success": DOMAIN_NONE, "denied": CALLER, "error": DEPENDENCY}

    def __init__(self, metrics: Metrics):
        self.metrics = metrics

    def record(self, event) -> None:
        if event.action != "invoke":
            return
        labels = {"initiative": event.initiative_id, "tool": event.tool_name}
        self.metrics.record(
            "gateway.tool.calls",
            outcome=event.outcome,
            failure_domain=self._DOMAIN.get(event.outcome, UNCLASSIFIED),
            **labels,
        )
        self.metrics.record("gateway.tool.duration_ms", event.latency_ms, **labels)
        self.metrics.failure("gateway", self._DOMAIN.get(event.outcome, UNCLASSIFIED))


class KnowledgeMetricsObserver:
    """RetrievalObserver: one retrieval as catalog metrics. Counts and timings only."""

    _DOMAIN = {
        "invalid_request": CALLER,
        "knowledge_source_not_found": CALLER,
        "authorization_failed": CALLER,
        "knowledge_unavailable": DEPENDENCY,
    }

    def __init__(self, metrics: Metrics):
        self.metrics = metrics

    def retrieval(self, trace) -> None:
        initiative = trace.initiative_id
        domain = DOMAIN_NONE
        if trace.error_code is not None:
            domain = self._DOMAIN.get(trace.error_code, PLATFORM)
        self.metrics.record(
            "knowledge.retrievals",
            initiative=initiative,
            mode=trace.mode,
            outcome=trace.outcome,
            failure_domain=domain,
        )
        for stage, elapsed in trace.duration_ms.items():
            self.metrics.record(
                "knowledge.retrieval.stage.duration_ms", elapsed, initiative=initiative, stage=stage
            )
        for stage, count in trace.candidates.items():
            self.metrics.record(
                "knowledge.retrieval.candidates", count, initiative=initiative, stage=stage
            )
        for reason in trace.degraded:
            self.metrics.record(
                "knowledge.retrieval.degraded", initiative=initiative, reason=reason
            )


class MetricsTelemetry:
    """Harness TelemetryProvider: model usage, cost and capability-agent run indicators."""

    _NAMES = (
        frozenset(name for name in CATALOG if name.startswith("model."))
        - {"model.calls", "model.call.duration_ms"}
    ) | frozenset(
        {
            "capability.reasoning_steps",
            "capability.tool_calls",
            "capability.repair_attempts",
            "capability.limit_exhausted",
        }
    )

    def __init__(self, metrics: Metrics):
        self.metrics = metrics

    def record_event(self, name, *, context) -> None:
        return None

    def record_metric(self, name: str, value: float, *, context) -> None:
        if name in self._NAMES:
            self.metrics.record(name, value, initiative=context.initiative_id)

    def record_error(self, error, *, context) -> None:
        return None


class Fanout:
    """Forward one port call to several providers; one failing does not stop the others."""

    def __init__(self, *targets):
        self._targets = targets

    def __getattr__(self, name):
        def call(*args, **kwargs):
            for target in self._targets:
                try:
                    getattr(target, name)(*args, **kwargs)
                except Exception:  # noqa: S112 - telemetry is best effort
                    continue

        return call


class MeteredApprovalRepository:
    """ApprovalRepository decorator: measures wait from the *committed* decision."""

    def __init__(self, inner, metrics: Metrics):
        self._inner, self._metrics = inner, metrics

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def commit(self, record, event, *, expected_version):
        saved = self._inner.commit(record, event, expected_version=expected_version)
        if saved.decided_at is not None and expected_version is not None:
            labels = {"initiative": saved.initiative_id, "outcome": saved.status.value}
            self._metrics.record("approval.decisions", **labels)
            self._metrics.record(
                "approval.wait_ms", _ms(saved.requested_at, saved.decided_at), **labels
            )
        return saved


class PlatformCollector:
    """Point-in-time gauges, read from the systems of record on each `collect()`."""

    def __init__(
        self,
        metrics: Metrics,
        *,
        agents=None,
        approvals=None,
        initiatives=(),
        readiness: ReadinessPolicy | Callable[[], ReadinessPolicy] | None = None,
    ):
        # `agents` is the AgentRegistryRepository: the collector needs every registered
        # agent, not the permission-filtered view a caller gets from discovery.
        # `readiness` is the trusted ReadinessPolicy dispatch uses (or a callable returning
        # it, so a registry whose policy is replaced is followed). It never comes from a
        # request. Without one the registry's own default policy applies.
        self.metrics, self.registry, self.approvals = metrics, agents, approvals
        self.readiness = readiness
        self.initiatives = tuple(initiatives)
        self.sources: dict[str, Callable[[], int]] = {}

    def collect(self) -> None:
        now = self.metrics.clock().astimezone(UTC)
        if self.registry is not None:
            statuses = {"healthy": 0, "degraded": 0, "unhealthy": 0, "unknown": 0, "disabled": 0}
            ready: dict[str, int] = {}
            policy = self.readiness() if callable(self.readiness) else self.readiness
            policy = policy or ReadinessPolicy()
            for agent in self.registry.list_all():
                # Raw registered health: what the last observation said, however old.
                status = agent.manifest.health.status if agent.enabled else "disabled"
                statuses[status] = statuses.get(status, 0) + 1
                for capability in agent.manifest.capabilities:
                    ready.setdefault(capability, 0)
                    # Dispatch readiness: the registry's own rule (enabled, health status
                    # allowed by policy, observation present, not from the future and
                    # fresh at `now`, manifest/A2A/agent-version compatibility for this
                    # capability). Permission grants belong to a principal and initiative,
                    # so that one rule is neutralized here rather than assumed: the gauge
                    # says an agent is dispatchable to *someone*, not to everyone.
                    reasons = eligibility_reasons(
                        agent,
                        now=now,
                        policy=policy,
                        required_capabilities=frozenset({capability}),
                        allowed_permissions=frozenset(agent.manifest.permissions),
                    )
                    if not reasons:
                        ready[capability] += 1
            for status, count in statuses.items():
                self.metrics.record("agents.registered", count, status=status)
            for capability, count in ready.items():
                self.metrics.record("capability.agents.ready", count, capability=capability)
        if self.approvals is not None:
            for initiative in self.initiatives:
                pending = self.approvals.list_pending(initiative)
                self.metrics.record("approval.pending", len(pending), initiative=initiative)
                oldest = min((item.requested_at for item in pending), default=None)
                self.metrics.record(
                    "approval.pending.oldest_age_ms",
                    _ms(oldest, now) if oldest is not None else 0,
                    initiative=initiative,
                )
        for source, read in self.sources.items():
            self.metrics.record("telemetry.dropped", read(), source=source)
