"""AIDLC-75: capability agents through the real orchestrator, registry, A2A adapters and policy.

Real: orchestrator, agent registry, planning, durable recovery, A2A server adapter and client
wire adapters, input/output schema validation against registered manifests, authorization,
the capability engine, model governance routing (registry, budget, quota, independence) and
telemetry. Doubles: the SDK transport channel, tool providers and model replies.
"""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from support.capability_runtime import (
    RecordingTelemetry,
    ScriptedModel,
    ScriptedTools,
    final_step,
    make_services,
    settings_for,
    tool_step,
)
from support.orchestration import OrchestrationConformance
from test_model_governance import FakeProvider
from test_model_governance import World as GovWorld

from ai_dlc.application.agent_harness import ExecutionStatus, Invocation, ModelRole
from ai_dlc.application.capability_agents.base import Bound
from ai_dlc.application.capability_agents.catalog import capability_manifest
from ai_dlc.application.capability_agents.change_impact import ChangeImpactAgent
from ai_dlc.application.capability_agents.contracts import (
    DIMENSIONS,
    ChangeImpactOutput,
    InvestigationOutput,
)
from ai_dlc.application.capability_agents.investigation import InvestigationAgent
from ai_dlc.application.capability_agents.settings import load_capability_settings
from ai_dlc.application.model_governance import GovernedModelProvider
from ai_dlc.application.observability.metrics import (
    Fanout,
    InMemoryMetricSink,
    Metrics,
    MetricsTelemetry,
)
from ai_dlc.application.observability.tracing import (
    InMemorySpanSink,
    Tracer,
    TracingTelemetry,
)
from ai_dlc.application.orchestrator.service import SingleAgentRequest
from ai_dlc.application.planning import PlanningRequest
from ai_dlc.application.workflow.recovery_models import StartExecution
from ai_dlc.domain.identity import Capability, ToolPermission

pytestmark = pytest.mark.contract
INITIATIVE = "travel-platform"
JIRA = {"key": "TRV-1", "summary": "Booking confirmation delayed", "description": "slow provider"}
CHUNK = {
    "source": "architecture",
    "chunks": [
        {"score": 0.9, "text": "Confirmations call the email provider.", "document_id": "a"}
    ],
}


class Stack:
    """The real platform stack plus capability agents registered purely through manifests."""

    def __init__(self, tmp_path, *, capabilities=frozenset(Capability)):
        self.harness = OrchestrationConformance(tmp_path, capabilities=capabilities)
        self.gov = GovWorld(
            deployments={"std-a": {"model_family": "fam-a"}},
        )
        self.telemetry = RecordingTelemetry()
        self.provider_calls = []
        self.model = None

    def provider(self, script):
        stack, scripted = self, ScriptedModel(*script)
        self.model = scripted

        class Provider(FakeProvider):
            async def invoke_model(self, role, request, *, context):
                result = await scripted.invoke_model(role, request, context=context)
                stack.provider_calls.append((role, request.metadata["deployment_id"]))
                return result.model_copy(
                    update={"metadata": {"usage": {"input_tokens": 100, "output_tokens": 50}}}
                )

        return GovernedModelProvider(
            self.gov.client(Provider()),
            self.gov.reg.reader,
            profile=self.gov.profile,
            initiative_revision=3,
        )

    def register(self, capability, agent_class, *, script, tools, settings=None):
        endpoint = f"https://{capability.value}.example.invalid/a2a"
        manifest = capability_manifest(
            capability,
            endpoint=endpoint,
            health={"status": "healthy", "checked_at": datetime.now(UTC)},
        )
        settings = settings or settings_for(INITIATIVE)
        governed = self.provider(script)
        services = make_services(
            None,
            None,
            settings=settings,
            telemetry=self.telemetry,
            bind=lambda context: Bound(tools=ScriptedTools(tools), model=governed),
        )
        self.harness.endpoints[endpoint] = lambda: agent_class(services)
        return self.harness.registry.register(manifest)

    def run(self, capability, **input):
        request = SingleAgentRequest(
            initiative_id=INITIATIVE, capability=capability, invocation=Invocation(input=input)
        )
        return asyncio.run(self.harness.orchestrator.execute(request, self.harness.principal))


@pytest.fixture
def stack(tmp_path):
    return Stack(tmp_path)


INVESTIGATE = [
    tool_step("jira_get_issue", project_key="TRV", issue_key="TRV-1"),
    tool_step("knowledge_search", source="architecture", query="confirmation"),
    final_step(
        findings=[
            {
                "finding_id": "f1",
                "statement": "Confirmations wait on the email provider.",
                "confidence": "medium",
                "evidence_ids": ["ev-1", "ev-2"],
            }
        ]
    ),
]
TOOLS = {"jira_get_issue": JIRA, "knowledge_search": CHUNK}


def test_an_investigation_runs_end_to_end_with_context_routing_and_telemetry(stack):
    stack.register(Capability.INVESTIGATION, InvestigationAgent, script=INVESTIGATE, tools=TOOLS)
    result = stack.run(Capability.INVESTIGATION, objective="why are confirmations slow?")
    assert result.status is ExecutionStatus.SUCCEEDED, result.error
    body = InvestigationOutput.model_validate(result.output)
    assert body.outcome == "completed" and len(body.evidence) == 2
    # initiative context: the trusted initiative and the platform request lineage
    assert body.lineage.initiative_id == INITIATIVE
    assert result.metadata["remote_task_id"]
    endpoint, wire, parent = stack.harness.calls[0]
    assert parent.initiative_id == INITIATIVE and wire.message.reference_task_ids == [
        parent.task_id
    ]
    # model routing: the standard-reasoning role was routed through the governed registry
    assert stack.provider_calls and {role for role, _ in stack.provider_calls} == {
        ModelRole.STANDARD_REASONING.value
    }
    assert {dep for _, dep in stack.provider_calls} == {"std-a"}
    # telemetry: names and counts only
    assert "capability.investigation.started" in stack.telemetry.events
    assert "capability.investigation.completed" in stack.telemetry.events
    dumped = json.dumps([stack.telemetry.events, stack.telemetry.metrics])
    assert "slow provider" not in dumped and "Confirmations" not in dumped


def test_agents_are_discovered_from_manifests_with_no_orchestrator_change(stack):
    for capability, agent in ((Capability.INVESTIGATION, InvestigationAgent),):
        stack.register(capability, agent, script=INVESTIGATE, tools=TOOLS)
    assert stack.run(
        Capability.CHANGE_IMPACT, objective="x", change_description="y"
    ).error.code == ("agent_not_found")
    stack.register(
        Capability.CHANGE_IMPACT,
        ChangeImpactAgent,
        script=[
            final_step(
                impacts=[],
                coverage=[
                    {"dimension": d, "status": "not_assessed", "reason": "none"} for d in DIMENSIONS
                ],
            )
        ],
        tools={},
    )
    found = stack.run(Capability.CHANGE_IMPACT, objective="x", change_description="y")
    assert found.status is ExecutionStatus.SUCCEEDED, found.error
    assert ChangeImpactOutput.model_validate(found.output).outcome == "insufficient_evidence"


def test_authorization_is_enforced_by_the_platform_before_any_agent_runs(tmp_path):
    stack = Stack(tmp_path, capabilities=frozenset({Capability.CHANGE_IMPACT}))
    stack.register(Capability.INVESTIGATION, InvestigationAgent, script=INVESTIGATE, tools=TOOLS)
    result = stack.run(Capability.INVESTIGATION, objective="x")
    assert result.status is not ExecutionStatus.SUCCEEDED and stack.harness.calls == []
    assert stack.model.calls == []


def test_a_malformed_request_is_rejected_by_the_registered_input_schema(stack):
    stack.register(Capability.INVESTIGATION, InvestigationAgent, script=INVESTIGATE, tools=TOOLS)
    result = stack.run(Capability.INVESTIGATION, objective="x", environment_class="production")
    assert result.status is not ExecutionStatus.SUCCEEDED and stack.model.calls == []


def test_a_multi_step_plan_passes_upstream_output_through_durable_execution(stack, tmp_path):
    stack.register(Capability.INVESTIGATION, InvestigationAgent, script=INVESTIGATE, tools=TOOLS)
    stack.register(
        Capability.CHANGE_IMPACT,
        ChangeImpactAgent,
        script=[
            final_step(
                impacts=[],
                coverage=[
                    {"dimension": d, "status": "not_assessed", "reason": "none"} for d in DIMENSIONS
                ],
            )
        ],
        tools={},
    )
    h = stack.harness
    accepted = h.planning.accept(
        PlanningRequest(
            initiative_id=INITIATIVE,
            request_id="request-1",
            correlation_id="correlation-1",
            steps=[
                {
                    "step_id": "investigate",
                    "capability": "investigation",
                    "invocation": {"input": {"objective": "why slow?"}},
                    "expected_output": {"type": "object"},
                },
                {
                    "step_id": "impact",
                    "capability": "change_impact",
                    "dependencies": ["investigate"],
                    "upstream_outputs": {"investigation": "investigate"},
                    "invocation": {
                        "input": {"objective": "assess", "change_description": "add retry"}
                    },
                    "expected_output": {"type": "object"},
                },
            ],
        ),
        h.principal,
    )
    record = h.recovery.start(
        StartExecution(
            plan_id=accepted.plan_id, initiative_id=accepted.initiative_id, idempotency_key="e2e"
        ),
        h.principal,
    )
    from ai_dlc.application.workflow.recovery_models import ExecutionRequest

    done = asyncio.run(
        h.recovery.resume(
            ExecutionRequest(execution_id=record.execution_id, initiative_id=record.initiative_id),
            h.principal,
        )
    )
    assert done.state == "succeeded"
    first, second = done.steps
    assert first.result.output["outcome"] == "completed"
    assert second.result.output["capability"] == "change_impact"
    # the upstream investigation reached the second agent's model as (unverified) context
    assert "Confirmations wait on the email provider" in stack.model.calls[0][1]


def test_the_agent_package_has_no_initiative_specific_code_so_any_initiative_runs_unchanged():
    package = Path(__file__).resolve().parents[1] / "src/ai_dlc/application/capability_agents"
    for path in package.glob("*.py"):
        text = path.read_text()
        for name in ("travel-platform", "field-operations", "initiative-alpha"):
            assert name not in text, (path.name, name)


def test_example_settings_files_load_and_differ_only_by_configuration():
    root = Path(__file__).resolve().parents[1] / "configs/capability-agents"
    travel = load_capability_settings(root / "travel-platform.yaml")
    field = load_capability_settings(root / "field-operations.yaml")
    assert (travel.environment_class, field.environment_class) == ("non_production", "production")
    assert (travel.excerpts, field.excerpts) == ("bounded", "none")
    assert travel.policy(Capability.IMPLEMENTATION).require_approved_design is True
    assert ToolPermission.JIRA_READ  # permissions come from authorization, not these settings


def test_real_tracing_and_metrics_receive_capability_signals_without_content(stack):
    spans, sink = InMemorySpanSink(), InMemoryMetricSink()
    stack.telemetry = Fanout(
        MetricsTelemetry(Metrics(sink)), TracingTelemetry(Tracer(spans)), stack.telemetry
    )
    stack.register(Capability.INVESTIGATION, InvestigationAgent, script=INVESTIGATE, tools=TOOLS)
    assert stack.run(Capability.INVESTIGATION, objective="why slow?").status is (
        ExecutionStatus.SUCCEEDED
    )
    events = {span.attributes.get("event") for span in spans.spans if span.kind == "event"}
    assert {"capability.investigation.started", "capability.investigation.completed"} <= events
    names = {item.name: item.total for item in sink.series.values()}
    assert names["capability.tool_calls"] == 2 and names["capability.reasoning_steps"] == 3
    rendered = json.dumps([span.model_dump(mode="json") for span in spans.spans], default=str)
    assert "slow provider" not in rendered and "email provider" not in rendered


def _verify_published(publish, checks):
    """Real artifact service plus registry-routed reviewer; the verdict stays advisory."""
    from support.operational import OWNER
    from test_artifact_registry import World as ArtifactWorld
    from test_gateway import A

    from ai_dlc.application.agent_harness import create_agent_context
    from ai_dlc.application.capability_agents.artifacts import ArtifactServiceReader
    from ai_dlc.application.capability_agents.contracts import VerificationOutput
    from ai_dlc.application.capability_agents.verification import (
        VerificationAgent,
        VerificationExtras,
    )
    from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection
    from ai_dlc.application.review import ModelProvenance, ReviewRequirements

    artifacts = ArtifactWorld()
    published = publish(artifacts)
    resolved = artifacts.contexts.resolve(
        AuthenticatedRuntimeSelection(OWNER, A.initiative.id, "runtime", "corr-1")
    )
    context = create_agent_context(
        task_id="task-1",
        authorization=resolved.resolution.authorization,
        request_id="req-1",
        correlation_id="corr-1",
        trace_id="trace-1",
    )
    gov = GovWorld(
        deployments={
            "gen-a": {"model_family": "fam-a"},
            "rev-b": {"provider_id": "prov-b", "model_identifier": "m-b", "model_family": "fam-b"},
        }
    )
    generator = ModelProvenance.from_registry(
        gov.reg.reader.get("gen-a"), role=ModelRole.STANDARD_REASONING, execution_ref="exec-gen"
    )
    answered = []

    class Provider(FakeProvider):
        async def invoke_model(self, role, request, *, context):
            answered.append((role, request.metadata["deployment_id"]))
            reply = ScriptedModel(
                final_step(
                    criteria=[{"criterion_id": "ac-1", "result": "met", "evidence_ids": ["ev-1"]}]
                )
            )
            result = await reply.invoke_model(role, request, context=context)
            return result.model_copy(
                update={"metadata": {"usage": {"input_tokens": 10, "output_tokens": 5}}}
            )

    class Generators:
        async def generator_for(self, subject, context):
            return generator

    governed = GovernedModelProvider(
        gov.client(Provider()), gov.reg.reader, profile=A, initiative_revision=3
    )
    extras = VerificationExtras(
        ArtifactServiceReader(artifacts.artifacts),
        Generators(),
        governed,
        ReviewRequirements(True, False, True, False, False),
        None,
        checks,
    )
    services = make_services(
        None,
        None,
        settings=settings_for(A.initiative.id),
        bind=lambda ctx: Bound(tools=ScriptedTools(), model=governed, extras=extras),
    )
    result = asyncio.run(
        VerificationAgent(services).execute(
            Invocation(
                input={
                    "objective": "verify",
                    "subject_artifact_id": published.artifact_id,
                    "acceptance_criteria": [{"criterion_id": "ac-1", "statement": "It works."}],
                }
            ),
            context=context,
        )
    )
    assert result.status is ExecutionStatus.SUCCEEDED, result.error
    return published, VerificationOutput.model_validate(result.output), answered


def test_a_fabricated_uploaded_implementation_result_cannot_pass_through_the_real_service():
    from ai_dlc.application.capability_agents.checks import InMemoryCheckRecordStore

    claimed = {
        "validation": [
            {"kind": "build", "status": "passed", "exit_code": 0},
            {"kind": "test", "status": "passed", "exit_code": 0},
        ]
    }

    def publish(artifacts):
        return artifacts.publish(
            artifacts.workspace(),
            body=json.dumps(claimed).encode(),
            kind="implementation_result",
            title="Implementation result",
            media_type="application/json",
            reported_agent_id="implementation-agent",
        )

    published, body, answered = _verify_published(publish, InMemoryCheckRecordStore())
    assert published.producer.status == "reported"  # a claim, never a platform observation
    assert body.verdict == "inconclusive" and body.authority == "advisory"
    assert all(check.status == "not_run" for check in body.checks)
    assert body.subject.sha256 == published.sha256 and body.reviewer.independent


def test_a_published_implementation_artifact_is_verified_by_an_independent_reviewer(tmp_path):
    """Verified producer + lineage from a real step output, and a real persisted check record."""
    from types import SimpleNamespace

    from support.capability_checks import IDENTITY, make_record
    from support.capability_samples import implementation_output
    from support.operational import OWNER
    from test_gateway import A

    from ai_dlc.application.artifacts.service import ArtifactService, PublishStepOutput
    from ai_dlc.application.capability_agents.checks import InMemoryCheckRecordStore
    from ai_dlc.application.capability_agents.contracts import ImplementationOutput
    from ai_dlc.application.workspace.service import CreateTask

    store = InMemoryCheckRecordStore()
    records = [
        make_record(A.initiative.id, kind=kind, execution="exec-real") for kind in ("build", "test")
    ]
    asyncio.run(store.put_many(tuple(records)))
    validation = [
        {
            "kind": r.kind,
            "build_profile_id": r.build_profile_id,
            "repository_id": r.repository_id,
            "status": "passed",
            "exit_code": 0,
            "content_identity": IDENTITY,
            "applies_to_final": True,
            "record_id": r.record_id,
            "verified": True,
        }
        for r in records
    ]
    output = ImplementationOutput.model_validate(
        implementation_output(validation=validation, content_identity=IDENTITY)
    ).model_dump(mode="json")

    def publish(world):
        where = world.workspace()
        task = world.workspaces.create_task(
            CreateTask(
                initiative_id=where["initiative_id"],
                workspace_id=where["workspace_id"],
                title="Implement",
            ),
            OWNER,
        )
        repository = world.workspaces.repository
        stored = repository.get_task(where["initiative_id"], where["workspace_id"], task.task_id)
        repository.update_task(
            stored.model_copy(
                update={
                    "plan_id": "plan-1",
                    "plan_initiative_revision": 1,
                    "execution_id": "exec-real",
                    "execution_initiative_revision": 1,
                }
            ),
            expected_revision=stored.revision,
        )
        step = SimpleNamespace(
            step_id="implement",
            state="succeeded",
            result=SimpleNamespace(
                output=output,
                agent_id="implementation-agent",
                capability=Capability.IMPLEMENTATION,
                remote_task_id=None,
                evidence_metadata=None,
            ),
            attempts=[
                SimpleNamespace(outcome="succeeded", number=1, agent_id="implementation-agent")
            ],
        )
        execution = SimpleNamespace(execution_id="exec-real", trace_id="trace-1", steps=[step])
        # Only the execution-status edge is a double; publishing and reading are the real services.
        service = ArtifactService(
            world.workspaces,
            world.artifacts.repository,
            world.artifacts.bodies,
            world.bindings,
            recovery=SimpleNamespace(status=lambda request, principal: execution),
            clock=world.clock,
        )
        world.artifacts = service
        return service.publish_step_output(
            PublishStepOutput(
                **where,
                task_id=task.task_id,
                step_id="implement",
                kind="implementation_result",
                title="Implementation result",
                store_id="deliverables",
            ),
            OWNER,
        ).artifact

    published, body, answered = _verify_published(publish, store)
    assert (published.producer.status, published.lineage.execution_id) == ("verified", "exec-real")
    assert body.verdict == "pass" and body.authority == "advisory"
    assert [c.status for c in body.checks] == ["passed", "passed"]
    assert body.subject.sha256 == published.sha256 and body.subject.unchanged_during_review
    assert body.reviewer.deployment_id == "rev-b" and body.reviewer.independent
    assert answered == [("independent_reviewer", "rev-b")]
