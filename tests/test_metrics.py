"""AIDLC-65: platform metrics, their authorization boundary, and generated dashboards/alarms."""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import test_approval
from support.operational import ADMIN, OUTSIDER, OWNER, TABLE, TickingClock
from test_gateway import USER, A
from test_planning import step
from test_task_execution import PEER, World, run
from test_tracing import context_for

from ai_dlc.adapters.agent_registry.in_memory import InMemoryAgentRegistryRepository
from ai_dlc.adapters.approval import InMemoryApprovalRepository
from ai_dlc.adapters.observability import cloudwatch
from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.application.agent_harness import (
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
)
from ai_dlc.application.agent_registry import AgentManifest, AgentRegistry
from ai_dlc.application.gateway.router import GatewayTelemetryEvent
from ai_dlc.application.observability.metrics import (
    CATALOG,
    NAMESPACE,
    EmfMetricSink,
    ExecutionMetricsObserver,
    Fanout,
    GatewayMetricsSink,
    InMemoryMetricSink,
    MeteredApprovalRepository,
    Metrics,
    MetricsTelemetry,
    PlatformCollector,
    SpanMetricsSink,
    failure_domain,
)
from ai_dlc.application.observability.metrics_query import MetricsQueryService, MetricsRequest
from ai_dlc.application.observability.tracing import (
    ExecutionTraceObserver,
    TracedModelProvider,
    TracedToolProvider,
    Tracer,
    TracingTelemetry,
)
from ai_dlc.application.workspace.ports import WorkspaceError

AID = A.initiative.id
ROOT = Path(__file__).resolve().parents[1]


class Measured:
    """The task-execution world with metrics attached as the composition root attaches them."""

    def __init__(self, tmp_path, monkeypatch):
        self.w = World(tmp_path, monkeypatch)
        self.sink = InMemoryMetricSink()
        self.lines: list[dict] = []
        self.metrics = Metrics(
            self.sink,
            EmfMetricSink(lambda line: self.lines.append(json.loads(line))),
            clock=self.w.f.clock,
        )
        self.tracer = Tracer(SpanMetricsSink(self.metrics), clock=self.w.f.clock)
        self.w.f.orchestrator.tracer = self.tracer
        self.w.tasks = self.stack()

    def stack(self):
        tasks = self.w.stack()
        tasks.recovery.observers = (
            ExecutionTraceObserver(self.tracer),
            ExecutionMetricsObserver(self.metrics),
        )
        return tasks

    def value(self, name, **labels):
        return self.sink.value(name, **labels)


def test_catalog_labels_are_bounded_and_never_identify_people_or_tasks():
    allowed = {
        "initiative", "capability", "outcome", "failure_domain", "operation", "status_class",
        "tool", "model_role", "status", "source", "mode", "stage", "reason",
    }  # fmt: skip
    assert {label for d in CATALOG.values() for label in d.labels} == allowed
    for definition in CATALOG.values():
        # Everything segmented by initiative is also published as a roll-up without it.
        assert definition.labels in definition.dimension_sets
        if "initiative" in definition.labels:
            assert len(definition.dimension_sets) == 2
            assert "initiative" not in definition.dimension_sets[1]

    sink = InMemoryMetricSink()
    metrics = Metrics(sink, clock=TickingClock())
    metrics.record(
        "tool.invocations", initiative=AID, tool="jira.search", outcome="ok",
        failure_domain="none", principal_id="alice", task_id="t-1", prompt="secret text",
    )  # fmt: skip
    (series,) = sink.read()
    assert series.labels == {
        "initiative": AID, "tool": "jira.search", "outcome": "ok", "failure_domain": "none",
    }  # fmt: skip
    # Free text and missing values cannot become label values.
    metrics.record("tool.invocations", initiative=AID, tool="a tool with spaces", outcome="ok")
    labels = sink.read()[-1].labels
    assert (labels["tool"], labels["failure_domain"]) == ("_invalid", "unknown")
    # Cardinality is capped per metric and label.
    for index in range(260):
        metrics.record("tool.duration_ms", 1, initiative=AID, tool=f"tool-{index}")
    tools = {s.labels["tool"] for s in sink.read() if s.name == "tool.duration_ms"}
    assert len(tools) == 201 and "_other" in tools
    assert sink.value("tool.duration_ms", tool="_other") == 60
    # Not in the catalog, or not a sane number: dropped and counted.
    for name, value in (
        ("made.up", 1), ("api.requests", float("nan")), ("api.requests", -1),
        ("api.requests", True), ("api.requests", "1"),
    ):  # fmt: skip
        metrics.record(name, value)
    assert metrics.dropped == 5 and not [s for s in sink.read() if s.name == "made.up"]

    class Broken:
        def emit(self, point):
            raise RuntimeError("sink down")

    resilient = Metrics(Broken(), sink)
    resilient.record("task.executions.admitted", initiative=AID)
    assert resilient.dropped == 1 and sink.value("task.executions.admitted") == 1


@pytest.mark.parametrize(
    "code,domain",
    [
        ("execution_storage_failed", "platform"),
        ("workspace_storage_failed", "platform"),
        ("artifact_store_unavailable", "platform"),
        ("tasks_not_configured", "platform"),
        ("plan_persistence_failed", "platform"),
        ("interrupted", "platform"),
        ("remote_unavailable", "dependency"),
        ("remote_execution_failed", "dependency"),
        ("remote_timeout", "dependency"),
        ("agent_not_found", "dependency"),
        ("provider_execution_failed", "dependency"),
        ("invalid_output", "dependency"),
        ("authorization_failed", "caller"),
        ("invalid_request", "caller"),
        ("task_not_found", "caller"),
        ("model_budget_exhausted", "caller"),
        ("something_new", "unclassified"),
        (None, "unclassified"),
    ],
)
def test_failures_are_classified_by_who_has_to_act(code, domain):
    assert failure_domain(code) == domain
    assert failure_domain(code, ok=True) == "none"


def test_task_metrics_are_counted_once_from_committed_transitions(tmp_path, monkeypatch):
    m = Measured(tmp_path, monkeypatch)
    ref = m.w.task(steps=[step("a"), step("b", "verification", deps=("a",))], start=False)
    for _ in range(3):  # idempotent admission is one execution
        m.stack().start(ref, USER)
    assert m.value("task.executions.admitted", initiative=AID) == 1

    m.w.f.modes.extend(["rejected", "pending"])
    run(m.w.tasks.resume(ref, USER))  # a rejected, b blocked
    m.w.f.clock.advance(3)
    run(m.stack().resume(ref, USER))  # a retried -> outcome unknown
    assert m.value("task.executions.uncertain", initiative=AID) == 1
    assert m.value("task.executions.finished") == 0
    done = run(m.stack().resume(ref, USER))  # reconciled, b runs
    assert done.task.state == "completed"
    # Later resumes, status reads and other workers change nothing.
    for _ in range(3):
        run(m.stack().resume(ref, USER))
        m.stack().status(ref, USER)

    attempts = {"initiative": AID, "capability": "investigation"}
    assert m.value("step.attempts", **attempts, outcome="failed", failure_domain="dependency") == 1
    assert m.value("step.attempts", **attempts, outcome="uncertain") == 1
    assert m.value("step.attempts", capability="verification", outcome="succeeded") == 1
    assert m.value("step.attempts") == 3
    assert m.value("step.retries", **attempts) == 1
    assert m.value("step.reconciliations", **attempts, outcome="succeeded") == 1
    assert m.value("step.decided_without_dispatch", outcome="blocked") == 1
    assert m.value("task.execution.passes", outcome="partial") == 0
    assert [
        m.value("task.execution.passes", outcome=o) for o in ("failed", "uncertain", "succeeded")
    ] == [1, 1, 1]
    assert m.value("task.executions.finished", initiative=AID, outcome="succeeded") == 1
    assert m.value("task.executions.finished") == 1
    # Duration comes from persisted timestamps, including the 3 s spent waiting to retry.
    (duration,) = [s for s in m.sink.read() if s.name == "task.execution.duration_ms"]
    assert duration.count == 1 and duration.total >= 3000
    assert m.value("a2a.dispatches", capability="investigation") == 3  # send, send, reconcile
    assert m.value("a2a.dispatches", outcome="error", failure_domain="dependency") == 2
    assert m.value("failures", source="step", failure_domain="dependency") == 2
    assert m.value("failures", failure_domain="platform") == 0
    assert m.metrics.dropped == 0 and m.w.tasks.recovery.observer_failures == 0

    cancelled = m.w.task()
    run(m.stack().cancel(cancelled, USER))
    assert m.value("task.executions.finished", outcome="cancelled") == 1
    assert m.value("task.executions.admitted") == 2


def test_platform_and_dependency_failures_are_distinguished_at_the_api(tmp_path, monkeypatch):
    m = Measured(tmp_path, monkeypatch)
    principal = {"current": USER}
    app = RuntimeApp(
        Dependencies(
            SimpleNamespace(authenticate=lambda _: principal["current"]),
            m.w.f.orchestrator,
            workspaces=m.w.workspaces,
            tasks=m.w.tasks,
            tracer=m.tracer,
        )
    )
    ref = m.w.task(visibility="initiative").model_dump()

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://host",
            headers={"Authorization": "Bearer x"},
        ) as client:

            async def post(operation, request):
                response = await client.post(
                    "/invocations", json={"operation": operation, "request": request}
                )
                return response.status_code

            m.w.backend.dynamodb.fail("get_item", "InternalServerError")
            assert await post("task.status", ref) == 503  # our storage
            m.w.f.modes.append("failed")
            assert await post("task.resume", ref) == 200  # the remote agent failed
            principal["current"] = PEER
            assert await post("task.resume", ref) == 403  # the caller may not do this
            assert await post("task.trace", ref) == 503  # not configured on this host
            assert await post("no.such.operation", ref) == 400

    run(scenario())
    assert (
        m.value(
            "api.requests", operation="task.status", status_class="5xx", failure_domain="platform"
        )
        == 1
    )
    assert (
        m.value("api.requests", operation="task.resume", status_class="2xx", failure_domain="none")
        == 1
    )
    assert (
        m.value(
            "api.requests", operation="task.resume", status_class="4xx", failure_domain="caller"
        )
        == 1
    )
    assert m.value("failures", source="api", failure_domain="platform") == 2
    assert m.value("failures", source="api", failure_domain="caller") == 2
    # The agent's failure is a dependency failure of the step, not a platform failure.
    assert m.value("failures", source="step", failure_domain="dependency") == 1
    assert m.value("failures", source="step", failure_domain="platform") == 0
    assert m.value("step.attempts", outcome="failed", failure_domain="dependency") == 1
    # An operation name outside the known set never becomes a label value.
    assert {s.labels["operation"] for s in m.sink.read() if s.name == "api.requests"} <= {
        "task.status", "task.resume", "task.trace", "invoke", "unknown",
    }  # fmt: skip
    (latency,) = [
        s for s in m.sink.read()
        if s.name == "api.request.duration_ms" and s.labels["operation"] == "task.status"
    ]  # fmt: skip
    assert latency.count == 1 and latency.minimum >= 0


def test_tool_model_and_gateway_usage_failures_and_cost(tmp_path, monkeypatch):
    m = Measured(tmp_path, monkeypatch)
    ref = m.w.task()
    context = context_for(SimpleNamespace(w=m.w), ref)

    def result(ok, code=None):
        return ExecutionResult(
            status=ExecutionStatus.SUCCEEDED if ok else ExecutionStatus.FAILED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            output={"ok": True} if ok else None,
            error=None if ok else ExecutionError(code=code, message="private"),
        )

    class Tools:
        async def invoke_tool(self, name, request, *, context):
            m.w.f.clock.advance(0.2)
            return result(name != "git.push", "provider_execution_failed")

    class Models:
        async def invoke_model(self, role, request, *, context):
            m.w.f.clock.advance(2)
            return result(False, "model_budget_exhausted")

    tools, models = TracedToolProvider(Tools(), m.tracer), TracedModelProvider(Models(), m.tracer)
    request = Invocation(input={})
    for name in ("jira.search", "jira.search", "git.push"):
        run(tools.invoke_tool(name, request, context=context))
    run(models.invoke_model("reasoning", request, context=context))
    assert m.value("tool.invocations", initiative=AID, tool="jira.search", outcome="ok") == 2
    assert m.value("tool.invocations", tool="git.push", failure_domain="dependency") == 1
    assert m.value("failures", source="tool", failure_domain="dependency") == 1
    (latency,) = [
        s for s in m.sink.read() if s.name == "tool.duration_ms" and s.labels["tool"] == "git.push"
    ]
    assert latency.total == 200
    assert m.value("model.calls", model_role="reasoning", failure_domain="caller") == 1
    assert [s.total for s in m.sink.read() if s.name == "model.call.duration_ms"] == [2000]

    # Model governance reports usage and cost through the harness TelemetryProvider port.
    telemetry = Fanout(MetricsTelemetry(m.metrics), TracingTelemetry(m.tracer), object())
    for name, value in (
        ("model.invocations", 1), ("model.tokens.input", 1200), ("model.tokens.output", 300),
        ("model.cost.recorded", 0.042), ("model.budget.utilization", 0.4),
        ("model.budget.exhausted", 1), ("model.accounting.unknown", 1),
        ("model.calls", 99), ("not.cataloged", 1),
    ):  # fmt: skip
        telemetry.record_metric(name, value, context=context)
    telemetry.record_event("model.usage_recorded", context=context)
    assert m.value("model.tokens.input", initiative=AID) == 1200
    assert m.value("model.tokens.output", initiative=AID) == 300
    assert m.value("model.cost.recorded", initiative=AID) == pytest.approx(0.042)
    assert m.value("model.budget.utilization", initiative=AID) == 0.4
    assert m.value("model.budget.exhausted") == m.value("model.accounting.unknown") == 1
    assert m.value("model.calls") == 1 and m.metrics.dropped == 0

    gateway = GatewayMetricsSink(m.metrics)
    for outcome in ("success", "error", "denied", "weird"):
        gateway.record(
            GatewayTelemetryEvent("c", "user-1", AID, "invoke", "jira.search", outcome, 30)
        )
    gateway.record(GatewayTelemetryEvent("c", "user-1", AID, "discovery", None, "success", 5))
    assert m.value("gateway.tool.calls", initiative=AID, tool="jira.search") == 4
    assert m.value("gateway.tool.calls", outcome="error", failure_domain="dependency") == 1
    assert m.value("gateway.tool.calls", outcome="denied", failure_domain="caller") == 1
    assert m.value("gateway.tool.calls", outcome="weird", failure_domain="unclassified") == 1
    assert "user-1" not in json.dumps(m.lines) and USER.subject_id not in json.dumps(m.lines)


def agent_manifest(agent_id, capabilities, status, checked_at, **fields):
    return AgentManifest(
        health={"status": status, "checked_at": checked_at},
        agent_id=agent_id,
        name=agent_id,
        description="agent",
        agent_version=fields.pop("agent_version", "1.0.0"),
        a2a_endpoint="https://example.invalid/a2a",
        capabilities=capabilities,
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        **fields,
    )


def readiness_world(policy=None):
    clock = TickingClock()
    sink = InMemoryMetricSink()
    agents = InMemoryAgentRegistryRepository()
    registry = AgentRegistry(agents, clock=clock, policy=policy)
    collector = PlatformCollector(
        Metrics(sink, clock=clock), agents=agents, readiness=lambda: registry.policy
    )

    def ready(capability):
        collector.collect()
        return sink.value("capability.agents.ready", capability=capability)

    def discoverable(capability, permissions=frozenset()):
        return len(
            registry.discover(
                required_capabilities=frozenset({capability}), allowed_permissions=permissions
            )
        )

    return SimpleNamespace(
        clock=clock, sink=sink, agents=agents, registry=registry, collector=collector,
        ready=ready, discoverable=discoverable,
    )  # fmt: skip


def test_readiness_gauge_follows_registry_freshness_without_a_registration_update():
    w = readiness_world()
    fresh = w.clock()
    w.registry.register(agent_manifest("inv-1", ("investigation",), "healthy", fresh))
    w.registry.register(
        agent_manifest("old-1", ("verification",), "healthy", fresh - timedelta(hours=1))
    )
    w.registry.register(agent_manifest("new-1", ("implementation",), "healthy", None))
    w.registry.register(
        agent_manifest("future-1", ("review",), "healthy", fresh + timedelta(minutes=10))
    )
    # Fresh observation: ready, and discovery agrees.
    assert w.ready("investigation") == 1 == w.discoverable("investigation")
    # The reviewed case: healthy but observed an hour ago is not dispatchable.
    assert w.ready("verification") == 0 == w.discoverable("verification")
    # Never observed, and observed "in the future", are not ready either.
    assert w.ready("implementation") == 0 == w.discoverable("implementation")
    assert w.ready("review") == 0 == w.discoverable("review")
    # Raw registered health is a different question and is reported separately.
    assert w.sink.value("agents.registered", status="healthy") == 4

    # Time passes with no registration or health update: readiness falls to zero.
    revision = w.registry.get("inv-1").revision
    w.clock.advance(299)
    assert w.ready("investigation") == 1
    w.clock.advance(2)
    assert w.ready("investigation") == 0 == w.discoverable("investigation")
    assert w.registry.get("inv-1").revision == revision
    assert w.sink.value("agents.registered", status="healthy") == 4
    # The future observation becomes current as the clock reaches it.
    w.clock.advance(400)
    assert w.ready("review") == 1 == w.discoverable("review")


def test_readiness_gauge_applies_the_configured_registry_policy():
    from ai_dlc.application.agent_registry.readiness import ReadinessPolicy

    w = readiness_world()
    now = w.clock()
    w.registry.register(agent_manifest("inv-1", ("investigation",), "healthy", now))
    w.registry.register(agent_manifest("inv-2", ("investigation",), "degraded", now))
    w.registry.register(agent_manifest("inv-3", ("investigation",), "unhealthy", now))
    w.registry.register(agent_manifest("inv-4", ("investigation",), "unknown", now))
    w.registry.register(
        agent_manifest("ver-1", ("verification",), "healthy", now, agent_version="1.4.0")
    )
    w.registry.register(
        agent_manifest("ver-2", ("verification", "review"), "healthy", now, agent_version="2.0.0")
    )
    record = w.registry.get("inv-1")
    disabled = agent_manifest("inv-5", ("investigation",), "healthy", now)
    w.agents.put(
        record.model_copy(update={"manifest": disabled, "revision": 1, "enabled": False}),
        expected_revision=None,
    )

    # Default policy: degraded agents are dispatchable; unhealthy, unknown, disabled are not.
    assert w.ready("investigation") == 2 == w.discoverable("investigation")
    assert w.ready("verification") == 2
    assert [
        w.sink.value("agents.registered", status=s)
        for s in ("healthy", "degraded", "unhealthy", "unknown", "disabled")
    ] == [3, 1, 1, 1, 1]

    # The collector follows the registry's policy object, as dispatch does.
    w.registry.policy = ReadinessPolicy(
        allow_degraded=False, required_agent_majors={"verification": 2}
    )
    assert w.ready("investigation") == 1 == w.discoverable("investigation")
    # Version compatibility is per capability: 1.x may not serve verification...
    assert w.ready("verification") == 1 == w.discoverable("verification")
    # ...and the restriction on verification does not affect the agent's other capability.
    assert w.ready("review") == 1 == w.discoverable("review")
    w.registry.policy = ReadinessPolicy(max_health_age_seconds=1)
    w.clock.advance(2)
    assert w.ready("investigation") == 0 == w.discoverable("investigation")

    # Without a configured policy the registry's default applies, not "status == healthy".
    w.registry.policy = ReadinessPolicy()
    w.clock.advance(-2)
    default = PlatformCollector(w.collector.metrics, agents=w.agents)
    default.collect()
    assert w.sink.value("capability.agents.ready", capability="investigation") == 2


def test_readiness_gauge_takes_no_authorization_grants():
    w = readiness_world()
    now = w.clock()
    w.registry.register(
        agent_manifest(
            "inv-1", ("investigation",), "healthy", now, permissions=frozenset({"jira.read"})
        )
    )
    # Whether a given principal may use the agent depends on that principal's grants.
    assert w.discoverable("investigation") == 0
    assert w.discoverable("investigation", frozenset({"jira.read"})) == 1
    # The global gauge neither receives grants nor claims the agent is ready for everyone:
    # it counts agents dispatchable to a principal who holds the agent's permissions.
    assert w.ready("investigation") == 1
    import inspect

    assert "permission" not in " ".join(inspect.signature(PlatformCollector.collect).parameters)
    assert set(inspect.signature(PlatformCollector.__init__).parameters) == {
        "self", "metrics", "agents", "approvals", "initiatives", "readiness",
    }  # fmt: skip


def test_composition_gives_the_collector_the_dispatch_readiness_policy():
    from test_workspace_service import World as WorkspaceWorld

    from ai_dlc.application.agent_registry.readiness import ReadinessPolicy
    from ai_dlc.composition.operational import build_operational_state

    w = WorkspaceWorld()
    agents = InMemoryAgentRegistryRepository()
    strict = ReadinessPolicy(allow_degraded=False, max_health_age_seconds=60)
    registry = AgentRegistry(agents, clock=w.clock, policy=strict)
    registry.register(agent_manifest("inv-1", ("investigation",), "degraded", w.clock()))
    registry.register(agent_manifest("ver-1", ("verification",), "healthy", w.clock()))
    common = dict(
        dynamodb_client=w.client, table_name=TABLE, contexts=w.contexts,
        authorization=w.authorization, clock=w.clock, agent_repository=agents,
    )  # fmt: skip

    def ready(state, capability):
        state.collector.collect()
        return state.metrics.sinks[0].value("capability.agents.ready", capability=capability)

    # The registry dispatch discovers through supplies the policy.
    state = build_operational_state(**common, registry=registry)
    assert (ready(state, "investigation"), ready(state, "verification")) == (0, 1)
    # An orchestrator configured with its own readiness policy is what dispatch enforces.
    orchestrator = SimpleNamespace(readiness_policy=ReadinessPolicy(), tracer=None)
    state = build_operational_state(**common, registry=registry, orchestrator=orchestrator)
    assert (ready(state, "investigation"), ready(state, "verification")) == (1, 1)
    # Policy replaced after wiring is followed; so is the clock.
    orchestrator.readiness_policy = strict
    assert ready(state, "investigation") == 0
    w.clock.advance(61)
    assert ready(state, "verification") == 0
    # No registry here: an explicit trusted policy, else the registry default.
    explicit = build_operational_state(**common, readiness_policy=strict)
    assert ready(explicit, "investigation") == 0


def test_approval_wait_and_pipeline_health_are_read_from_systems_of_record():
    clock = TickingClock()
    sink = InMemoryMetricSink()
    metrics = Metrics(sink, clock=clock)

    repository = MeteredApprovalRepository(InMemoryApprovalRepository(), metrics)
    service, _ = test_approval.setup(repository)
    first = test_approval.pending(service, key="one")
    second = test_approval.pending(service, test_approval.jira_request(), key="two")
    initiative = test_approval.PROFILE.initiative.id
    assert sink.value("approval.decisions") == 0  # a request is not a decision

    collector = PlatformCollector(metrics, approvals=repository, initiatives=(initiative,))
    collector.sources["spans"] = lambda: 7
    # Ages are measured from the persisted request time of each approval.
    metrics.clock = lambda: first.requested_at + timedelta(minutes=30)
    collector.collect()
    assert sink.value("approval.pending", initiative=initiative) == 2
    assert sink.value("approval.pending.oldest_age_ms", initiative=initiative) == 30 * 60 * 1000
    assert sink.value("telemetry.dropped", source="spans") == 7

    service._clock = lambda: first.requested_at + timedelta(hours=2)
    service.approve(
        first.approval_id, test_approval.APPROVER, profile=test_approval.PROFILE, expected_version=1
    )
    service.reject(
        second.approval_id,
        test_approval.APPROVER,
        profile=test_approval.PROFILE,
        expected_version=1,
    )
    assert sink.value("approval.decisions", initiative=initiative, outcome="approved") == 1
    assert sink.value("approval.decisions", outcome="rejected") == 1
    assert sink.value("approval.wait_ms", outcome="approved") == 2 * 60 * 60 * 1000
    # Repeating a decision is idempotent and commits nothing, so nothing is measured again.
    repeated = service.approve(
        first.approval_id,
        test_approval.APPROVER,
        profile=test_approval.PROFILE,
        expected_version=1,
    )
    assert repeated.version == 2
    # A conflicting decision is refused and is not measured either.
    with pytest.raises(test_approval.ApprovalInvalidTransitionError):
        service.reject(
            first.approval_id,
            test_approval.APPROVER,
            profile=test_approval.PROFILE,
            expected_version=2,
        )
    assert sink.value("approval.decisions") == 2
    collector.collect()
    assert sink.value("approval.pending", initiative=initiative) == 0


def test_initiative_metrics_view_exposes_only_the_callers_own_initiative():
    from test_workspace_service import World as WorkspaceWorld

    w = WorkspaceWorld()
    sink = InMemoryMetricSink()
    metrics = Metrics(sink, clock=w.clock)
    metrics.record("task.executions.admitted", initiative=AID)
    metrics.record("task.executions.admitted", initiative="initiative-beta")
    metrics.record(
        "step.attempts",
        initiative=AID,
        capability="investigation",
        outcome="succeeded",
        failure_domain="none",
    )
    metrics.record(
        "api.requests", operation="task.start", status_class="2xx", failure_domain="none"
    )
    queries = MetricsQueryService(w.service, sink)

    view = queries.initiative_metrics(MetricsRequest(initiative_id=AID), ADMIN)
    assert [s.name for s in view.series] == ["step.attempts", "task.executions.admitted"]
    assert {s.labels["initiative"] for s in view.series} == {AID}
    assert view.series[0].labels["capability"] == "investigation" and view.series[1].sum == 1
    decisions = len(w.decisions.events)
    for principal in (OWNER, OUTSIDER):  # member without the grant; member of another initiative
        with pytest.raises(WorkspaceError, match="authorization_failed"):
            queries.initiative_metrics(MetricsRequest(initiative_id=AID), principal)
    with pytest.raises(WorkspaceError, match="authorization_failed"):
        queries.initiative_metrics(MetricsRequest(initiative_id="initiative-beta"), ADMIN)
    assert len(w.decisions.events) > decisions  # refusals are audited decisions

    # A reader that ignores the filter still cannot leak another initiative's series.
    leaky = MetricsQueryService(w.service, SimpleNamespace(read=lambda **_: sink.read()))
    assert {
        s.labels["initiative"]
        for s in leaky.initiative_metrics(MetricsRequest(initiative_id=AID), ADMIN).series
    } == {AID}

    app = RuntimeApp(
        Dependencies(SimpleNamespace(authenticate=lambda _: ADMIN), None, metrics=queries)
    )

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://host",
            headers={"Authorization": "Bearer x"},
        ) as client:  # fmt: skip
            response = await client.post(
                "/invocations",
                json={"operation": "metrics.initiative", "request": {"initiative_id": AID}},
            )
            assert response.status_code == 200 and len(response.json()["series"]) == 2

    asyncio.run(scenario())


def test_emf_lines_declare_initiative_and_rollup_dimension_sets():
    lines = []
    metrics = Metrics(
        EmfMetricSink(lambda line: lines.append(json.loads(line))), clock=TickingClock()
    )
    metrics.record(
        "step.attempts",
        initiative=AID,
        capability="investigation",
        outcome="failed",
        failure_domain="dependency",
        user="x",
    )
    metrics.record(
        "step.attempt.duration_ms",
        1234,
        initiative=AID,
        capability="investigation",
        outcome="failed",
    )
    count, duration = lines
    directive = count["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == NAMESPACE == "AIDLC/Platform"
    assert directive["Dimensions"] == [
        ["initiative", "capability", "outcome", "failure_domain"],
        ["capability", "outcome", "failure_domain"],
    ]
    assert directive["Metrics"] == [{"Name": "step.attempts", "Unit": "Count"}]
    assert count["step.attempts"] == 1 and count["failure_domain"] == "dependency"
    assert set(count) == {
        "_aws",
        "initiative",
        "capability",
        "outcome",
        "failure_domain",
        "step.attempts",
    }
    assert duration["_aws"]["CloudWatchMetrics"][0]["Metrics"][0]["Unit"] == "Milliseconds"
    assert duration["step.attempt.duration_ms"] == 1234 and isinstance(
        count["_aws"]["Timestamp"], int
    )


def test_dashboard_and_alarm_definitions_match_the_catalog_and_the_checked_in_files():
    dashboard, alarms = cloudwatch.dashboard_body(), cloudwatch.alarms_template()
    folder = ROOT / "infrastructure/observability"
    assert json.loads((folder / "dashboard.json").read_text()) == dashboard
    assert json.loads((folder / "alarms.json").read_text()) == alarms

    resources = alarms["Resources"]
    definitions = {k: v["Properties"] for k, v in resources.items() if v["Type"].endswith("Alarm")}
    assert len(definitions) >= 15
    for properties in definitions.values():
        definition = CATALOG[properties["MetricName"]]
        names = tuple(item["Name"] for item in properties["Dimensions"])
        # Only dimension sets the platform really publishes can be alarmed on.
        assert names in definition.dimension_sets and properties["Namespace"] == NAMESPACE
        assert "initiative" not in names
        assert properties["AlarmActions"] == [{"Ref": "AlarmTopicArn"}]
    # Key failure signals: platform, dependency, uncertain work, budget, agents, approvals.
    domains = {
        (p["MetricName"], tuple(d["Value"] for d in p["Dimensions"])) for p in definitions.values()
    }
    for source in ("api", "step", "a2a"):
        assert ("failures", (source, "platform")) in domains
    for source in ("step", "a2a", "tool", "model", "gateway"):
        assert ("failures", (source, "dependency")) in domains
    assert {"UncertainExecutions", "ModelBudgetExhausted", "SlowApprovals"} <= set(definitions)
    assert definitions["NoReadyAgentInvestigation"]["TreatMissingData"] == "breaching"
    assert definitions["SlowApprovals"]["ExtendedStatistic"] == "p95"

    # The dashboard separates platform failures from downstream dependency failures.
    titles = {w["properties"].get("title", ""): w for w in dashboard["widgets"]}
    platform = json.dumps(titles["PLATFORM failures by source"])
    dependency = json.dumps(titles["DEPENDENCY failures by source"])
    assert '"platform"' in platform and '"dependency"' not in platform
    assert '"dependency"' in dependency and '"platform"' not in dependency
    body = json.dumps(dashboard)
    for name in ("task.executions.finished", "model.tokens.input", "model.cost.recorded",
                 "capability.agents.ready", "approval.wait_ms", "gateway.tool.calls"):  # fmt: skip
        assert name in body
    assert resources["Dashboard"]["Type"] == "AWS::CloudWatch::Dashboard"
    assert json.loads(resources["Dashboard"]["Properties"]["DashboardBody"]["Fn::Sub"]) == dashboard
    with pytest.raises(ValueError):
        cloudwatch._metric("step.attempts", {"initiative": AID}, "Sum")
    with pytest.raises(KeyError):
        cloudwatch._metric("made.up", {}, "Sum")
