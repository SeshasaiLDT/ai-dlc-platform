"""AIDLC-59 public orchestration contracts tested over real client/server wire adapters."""

import asyncio
from uuid import uuid4

import pytest
from support.orchestration import OUTPUT_SCHEMA, ContractAgent, OrchestrationConformance

from ai_dlc.application.agent_harness import ExecutionStatus, Invocation
from ai_dlc.application.orchestrator.service import SingleAgentRequest
from ai_dlc.application.planning import PlanError, PlanningRequest
from ai_dlc.application.workflow.recovery_models import ExecutionRequest, StartExecution
from ai_dlc.domain.identity import Capability

pytestmark = pytest.mark.contract


def single(harness, value="hello"):
    return SingleAgentRequest(
        initiative_id=harness.initiative_id,
        capability=Capability.INVESTIGATION,
        invocation=Invocation(input={"value": value}),
    )


def plan(harness):
    return harness.planning.accept(
        PlanningRequest(
            initiative_id=harness.initiative_id,
            request_id="request-1",
            correlation_id="correlation-1",
            steps=[
                {
                    "step_id": "investigate",
                    "capability": "investigation",
                    "invocation": {"input": {"value": "first"}},
                    "expected_output": OUTPUT_SCHEMA,
                },
                {
                    "step_id": "verify",
                    "capability": "verification",
                    "dependencies": ["investigate"],
                    "upstream_outputs": {"upstream": "investigate"},
                    "invocation": {"input": {"value": "second"}},
                    "expected_output": OUTPUT_SCHEMA,
                },
            ],
        ),
        harness.principal,
    )


def execute(harness, accepted):
    record = harness.recovery.start(
        StartExecution(
            plan_id=accepted.plan_id,
            initiative_id=accepted.initiative_id,
            idempotency_key="conformance",
        ),
        harness.principal,
    )
    return asyncio.run(
        harness.recovery.resume(
            ExecutionRequest(execution_id=record.execution_id, initiative_id=record.initiative_id),
            harness.principal,
        )
    )


@pytest.mark.parametrize("factory", [ContractAgent, lambda: ContractAgent(mode="success")])
def test_dynamic_agent_single_path_over_real_a2a_client_and_server(tmp_path, factory):
    harness = OrchestrationConformance(tmp_path)
    missing = asyncio.run(harness.orchestrator.execute(single(harness), harness.principal))
    assert missing.error.code == "agent_not_found"
    agent_id = f"agent-{uuid4().hex}"
    harness.register(agent_id, Capability.INVESTIGATION, factory)
    result = asyncio.run(harness.orchestrator.execute(single(harness), harness.principal))
    assert result.status == ExecutionStatus.SUCCEEDED
    assert result.output["echo"] == {"value": "hello"}
    assert result.output["evidence"][0]["source_id"] == "source-1"
    endpoint, wire, parent = harness.calls[0]
    assert endpoint == f"https://{agent_id}.example.invalid/a2a"
    assert wire.message.reference_task_ids == [parent.task_id]
    assert result.request_id == parent.request_id
    assert result.correlation_id == parent.correlation_id
    assert result.metadata["remote_task_id"] != parent.task_id
    assert result.metadata["delegation_message_id"] == wire.message.message_id


def test_dynamic_multi_agent_path_persists_outputs_lineage_and_evidence(tmp_path):
    harness = OrchestrationConformance(tmp_path)
    seen = []
    harness.register(
        f"discover-{uuid4().hex}", Capability.INVESTIGATION, lambda: ContractAgent(seen=seen)
    )
    harness.register(
        f"verify-{uuid4().hex}", Capability.VERIFICATION, lambda: ContractAgent(seen=seen)
    )
    accepted = plan(harness)
    record = execute(harness, accepted)
    assert record.state == "succeeded"
    assert len(harness.calls) == 2 and len(seen) == 2
    assert len({entry.task_id for entry in record.steps}) == 2
    first, second = record.steps
    assert second.result.output["echo"]["upstream"] == first.result.output
    assert second.result.upstream_sources == {"upstream": "investigate"}
    for _, wire, parent in harness.calls:
        assert parent.request_id == accepted.request_id
        assert parent.correlation_id == accepted.correlation_id
        assert parent.trace_id == record.trace_id
        assert parent.initiative_id == accepted.initiative_id
        assert wire.message.reference_task_ids == [parent.task_id]
    assert harness.recovery.repository.get(record.execution_id) == record
    assert harness.planning.repository.get(accepted.plan_id) == accepted
    assert seen[0][1].principal == harness.principal


@pytest.mark.parametrize("mode", ["failure", "timeout", "malformed"])
def test_single_path_failure_timeout_and_malformed_output_are_explicit(tmp_path, mode):
    harness = OrchestrationConformance(tmp_path)
    harness.register("new-agent", Capability.INVESTIGATION, lambda: ContractAgent(mode=mode))
    if mode == "timeout":
        harness.orchestrator.timeout = 0.02
    result = asyncio.run(harness.orchestrator.execute(single(harness), harness.principal))
    assert result.status != ExecutionStatus.SUCCEEDED
    assert result.error and result.output is None
    assert "private remote diagnostic" not in result.model_dump_json()
    if mode == "malformed":
        assert result.error.code == "invalid_output"
    assert len(harness.calls) == 1


@pytest.mark.parametrize("mode", ["failure", "timeout", "malformed"])
def test_workflow_failure_blocks_dependents_and_retains_durable_failure(tmp_path, mode):
    harness = OrchestrationConformance(tmp_path)
    harness.register("new-agent", Capability.INVESTIGATION, lambda: ContractAgent(mode=mode))
    harness.register("review-agent", Capability.VERIFICATION, ContractAgent)
    accepted = plan(harness)
    if mode == "timeout":
        harness.orchestrator.timeout = 0.02
    result = execute(harness, accepted)
    assert result.state in {"failed", "uncertain"}
    assert result.steps[0].state in {"failed", "uncertain"}
    assert result.steps[1].state == "blocked"
    assert result.steps[1].result.blocked_dependencies == ("investigate",)
    assert "private remote diagnostic" not in result.model_dump_json()
    assert len(harness.calls) == 1
    if mode == "failure":
        assert result.steps[0].result.error.code == "remote_execution_failed"


def test_unauthorized_delegation_never_reaches_registered_transport(tmp_path):
    harness = OrchestrationConformance(tmp_path, capabilities=frozenset())
    harness.register("new-agent", Capability.INVESTIGATION, ContractAgent)
    result = asyncio.run(harness.orchestrator.execute(single(harness), harness.principal))
    assert result.error.code == "authorization_failed"
    with pytest.raises(PlanError, match="authorization_failed"):
        plan(harness)
    assert not harness.calls


def test_permission_filtered_substitute_cannot_hide_unavailable_agent(tmp_path):
    harness = OrchestrationConformance(tmp_path)
    harness.register(
        "restricted", Capability.INVESTIGATION, ContractAgent, permissions=frozenset({"jira.write"})
    )
    result = asyncio.run(harness.orchestrator.execute(single(harness), harness.principal))
    assert result.error.code == "agent_not_found"
    assert not harness.calls


def test_accepted_plan_cannot_execute_after_authorization_is_revoked(tmp_path):
    from ai_dlc.application.authorization import RolePolicy

    harness = OrchestrationConformance(tmp_path)
    harness.register("discover", Capability.INVESTIGATION, ContractAgent)
    harness.register("verify", Capability.VERIFICATION, ContractAgent)
    accepted = plan(harness)
    harness.authorization._role_policy = RolePolicy()
    with pytest.raises(PlanError, match="authorization_failed"):
        execute(harness, accepted)
    assert not harness.calls


def test_business_identity_claims_do_not_replace_trusted_transport_context(tmp_path):
    harness = OrchestrationConformance(tmp_path)
    seen = []
    harness.register("new-agent", Capability.INVESTIGATION, lambda: ContractAgent(seen=seen))
    request = single(harness)
    request = request.model_copy(
        update={
            "invocation": Invocation(
                input={
                    "value": "test",
                    "principal": "forged-admin",
                    "initiative_id": "other",
                    "permissions": ["platform.manage"],
                }
            )
        }
    )
    result = asyncio.run(harness.orchestrator.execute(request, harness.principal))
    assert result.status == ExecutionStatus.SUCCEEDED
    assert seen[0][1].principal == harness.principal
    assert seen[0][1].initiative_id == harness.initiative_id


def test_manifest_input_contract_is_checked_before_a2a_dispatch(tmp_path):
    harness = OrchestrationConformance(tmp_path)
    harness.register("new-agent", Capability.INVESTIGATION, ContractAgent)
    request = single(harness).model_copy(update={"invocation": Invocation(input={"value": 123})})
    result = asyncio.run(harness.orchestrator.execute(request, harness.principal))
    assert result.error.code == "invalid_request"
    assert not harness.calls
