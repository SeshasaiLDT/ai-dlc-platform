"""AIDLC-68: Investigation agent over the real governed tool stack."""

import asyncio
import json
import re
from pathlib import Path

import pytest
from support.capability_runtime import (
    GOVERNED_PERMISSIONS,
    GovernedRuntime,
    RecordingTelemetry,
    ScriptedModel,
    chunk,
    final_step,
    invocation,
    make_services,
    settings_for,
    tool_step,
)
from support.enterprise import BUSINESS_CANARY, PROVIDER_CANARY, READ_PERMISSIONS

from ai_dlc.application.agent_harness import ExecutionStatus
from ai_dlc.application.capability_agents.contracts import InvestigationOutput
from ai_dlc.application.capability_agents.investigation import InvestigationAgent
from ai_dlc.domain.identity import ToolPermission

JIRA = {"project_key": "ALPHA", "issue_key": "ALPHA-1"}
SNOW = {"scope_id": "incident", "record_type": "incident", "record_id": "record-a"}
REPO = {"repository_id": "repo-a"}


def finding(*ids, fid="f1", statement="the change broke the call"):
    return {
        "finding_id": fid,
        "statement": statement,
        "confidence": "medium",
        "evidence_ids": list(ids),
    }


def offered_tools(model):
    return model.calls[0][1].split("Available tools:")[1].split("Final output")[0]


def investigate(runtime, model, *, environment="non_production", telemetry=None, input=None, **kw):
    settings = settings_for(runtime.initiative_id, environment=environment, **kw)
    services = make_services(model, runtime.tools, settings=settings, telemetry=telemetry)
    return asyncio.run(
        InvestigationAgent(services).execute(invocation(**(input or {})), context=runtime.context())
    )


@pytest.fixture
def rt():
    runtime = GovernedRuntime()
    runtime.store.rows.append(
        chunk(runtime.initiative_id, "architecture", "Orders call billing synchronously.")
    )
    return runtime


def test_investigates_across_jira_servicenow_knowledge_and_repository_with_cited_evidence(rt):
    model = ScriptedModel(
        tool_step("jira_get_issue", **JIRA),
        tool_step("servicenow_get_record", **SNOW),
        tool_step("knowledge_search", source="architecture", query="orders billing"),
        tool_step("git_remote_get_repository", **REPO),
        final_step(
            findings=[finding("ev-1", "ev-3")],
            recommended_actions=[
                {
                    "action": "Add a timeout to the billing call",
                    "rationale": "The synchronous call blocks orders",
                    "priority": "high",
                    "evidence_ids": ["ev-3"],
                }
            ],
        ),
    )
    out = investigate(rt, model)
    assert out.status is ExecutionStatus.SUCCEEDED
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "completed"
    assert {e.source_type for e in body.evidence} == {
        "jira",
        "servicenow",
        "knowledge",
        "repository",
    }
    assert {s.status for s in body.sources} == {"consulted"}
    assert body.recommended_actions[0].priority == "high"
    assert body.lineage.environment_class == "non_production"
    assert {c["source_id"] for c in out.metadata["citations"]} >= {
        "jira:ALPHA-1",
        "knowledge:architecture",
    }
    # every evidence digest is a SHA-256 of what the governed tool actually returned
    assert all(re.fullmatch(r"[0-9a-f]{64}", e.content_sha256) for e in body.evidence)


def test_non_production_keeps_bounded_excerpts_and_production_withholds_them(rt):
    def run(environment):
        model = ScriptedModel(
            tool_step("jira_get_issue", **JIRA), final_step(findings=[finding("ev-1")])
        )
        return InvestigationOutput.model_validate(
            investigate(rt, model, environment=environment).output
        ), model

    non_prod, model = run("non_production")
    prod, prod_model = run("production")
    assert BUSINESS_CANARY in (non_prod.evidence[0].excerpt or "")
    assert prod.evidence[0].excerpt is None
    assert prod.lineage.environment_class == "production"
    assert "Environment: production." in prod_model.calls[0][1]
    assert "Environment: non-production." in model.calls[0][1]
    # the digest still lets a reviewer confirm content without exposing it
    assert prod.evidence[0].content_sha256 == non_prod.evidence[0].content_sha256


def test_the_same_agent_serves_a_second_initiative_through_configuration_alone():
    beta = GovernedRuntime(index=1)
    beta.store.rows.append(chunk(beta.initiative_id, "architecture", "Beta design note."))
    model = ScriptedModel(
        tool_step("jira_get_issue", project_key="BETA", issue_key="BETA-1"),
        tool_step(
            "servicenow_get_record", scope_id="request", record_type="request", record_id="record-b"
        ),
        tool_step("git_remote_get_repository", repository_id="repo-b"),
        final_step(findings=[finding("ev-1", "ev-2", "ev-3")]),
    )
    out = investigate(beta, model, environment="production")
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "completed" and body.lineage.initiative_id == "initiative-beta"
    assert {e.source_id for e in body.evidence} == {"BETA-1", "record-b", "repo-b"}


def test_a_source_in_another_initiative_is_denied_not_read(rt):
    model = ScriptedModel(
        tool_step("jira_get_issue", project_key="BETA", issue_key="BETA-1"),
        final_step(findings=[], summary="could not read the issue"),
    )
    out = investigate(rt, model)
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "insufficient_evidence" and body.evidence == ()
    assert [(s.source_id, s.status) for s in body.sources] == [("BETA-1", "denied")]
    assert any(u.reason == "source_denied" for u in body.uncertainties)
    assert rt.world.jira.calls == []  # the provider was never reached


def test_a_reference_outside_the_authorized_scope_is_reported_denied_up_front(rt):
    model = ScriptedModel(final_step(findings=[], summary="nothing to go on"))
    out = investigate(
        rt, model, input={"references": {"jira_issues": ["BETA-1"], "repositories": ["repo-b"]}}
    )
    body = InvestigationOutput.model_validate(out.output)
    assert {(s.source_type, s.source_id, s.status) for s in body.sources} == {
        ("jira", "BETA-1", "denied"),
        ("repository", "repo-b", "denied"),
    }
    assert rt.world.calls() == []


def test_a_tool_the_user_may_not_use_is_not_offered_and_is_reported_denied():
    runtime = GovernedRuntime(permissions=READ_PERMISSIONS - {ToolPermission.SERVICENOW_READ})
    model = ScriptedModel(
        tool_step("servicenow_get_record", **SNOW), final_step(findings=[], summary="no access")
    )
    out = investigate(runtime, model)
    body = InvestigationOutput.model_validate(out.output)
    assert (
        "servicenow_get_record"
        not in model.calls[0][1].split("Available tools:")[1].split("Final output")[0]
    )
    assert [(s.source_id, s.status, s.error_code) for s in body.sources] == [
        ("record-a", "denied", "tool_not_offered")
    ]
    assert runtime.world.servicenow.calls == []


def test_policy_denial_by_the_governed_service_is_reported_not_hidden():
    from ai_dlc.application.tool_policy import ToolPolicyEffect
    from ai_dlc.application.tool_policy.operations import JiraOperation

    runtime = GovernedRuntime(policy_effects={JiraOperation.READ_ISSUE: ToolPolicyEffect.DENY})
    model = ScriptedModel(
        tool_step("jira_get_issue", **JIRA), final_step(findings=[], summary="denied")
    )
    body = InvestigationOutput.model_validate(investigate(runtime, model).output)
    assert body.sources[0].status == "denied" and body.sources[0].error_code
    assert body.outcome == "insufficient_evidence"


def test_an_unavailable_source_is_reported_unavailable_and_the_other_evidence_still_stands(rt):
    def broken(context, request):
        raise RuntimeError(PROVIDER_CANARY)

    rt.world.jira.overrides["get_issue"] = broken
    model = ScriptedModel(
        tool_step("jira_get_issue", **JIRA),
        tool_step("git_remote_get_repository", **REPO),
        final_step(findings=[finding("ev-1")]),
    )
    out = investigate(rt, model)
    body = InvestigationOutput.model_validate(out.output)
    statuses = {s.source_id: s.status for s in body.sources}
    assert statuses == {"ALPHA-1": "unavailable", "repo-a": "consulted"}
    assert any(u.reason == "source_unavailable" for u in body.uncertainties)
    assert PROVIDER_CANARY not in json.dumps(out.model_dump(mode="json"))


def test_an_empty_knowledge_source_is_not_presented_as_evidence_of_anything(rt):
    rt.store.rows.clear()
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="orders"),
        final_step(findings=[], summary="No design material found."),
    )
    body = InvestigationOutput.model_validate(investigate(rt, model).output)
    assert body.outcome == "insufficient_evidence" and body.findings == ()
    assert [(s.source_id, s.status) for s in body.sources] == [("architecture", "empty")]
    assert any(u.reason == "insufficient" for u in body.uncertainties)


def test_a_fabricated_citation_never_reaches_the_result(rt):
    model = ScriptedModel(
        tool_step("jira_get_issue", **JIRA),
        final_step(findings=[finding("ev-1", "ev-7")]),
        final_step(findings=[finding("ev-1")]),
    )
    body = InvestigationOutput.model_validate(investigate(rt, model).output)
    assert [e.evidence_id for e in body.evidence] == ["ev-1"]
    assert all(set(f.evidence_ids) <= {"ev-1"} for f in body.findings)


def test_investigation_is_read_only_and_never_offers_a_write_or_workspace_tool(rt):
    model = ScriptedModel(
        tool_step("jira_create_issue", project_key="ALPHA", issue_type="Task", summary="x"),
        tool_step("workspace_apply_patch", repository_id="repo-a", patch="x"),
        final_step(findings=[], summary="no writes possible"),
    )
    out = investigate(rt, model)
    offered = offered_tools(model)
    assert "create" not in offered and "workspace" not in offered
    assert rt.world.calls() == []
    assert out.status is ExecutionStatus.SUCCEEDED


def test_knowledge_retrieval_cannot_cross_initiatives_even_if_the_store_holds_both():
    alpha, beta = GovernedRuntime(index=0), GovernedRuntime(index=1)
    alpha.store.rows.extend(
        [
            chunk("initiative-alpha", "architecture", "alpha design"),
            chunk("initiative-beta", "architecture", "BETA-SECRET design"),
        ]
    )
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="design"),
        final_step(findings=[], summary="done"),
    )
    out = investigate(alpha, model)
    assert "BETA-SECRET" not in json.dumps(out.output) and "BETA-SECRET" not in model.calls[1][1]
    assert dict(alpha.store.queries[0].required_filters)["initiative_id"] == "initiative-alpha"
    del beta


def test_request_supplied_claims_cannot_change_the_environment_or_authority(rt):
    for claim in (
        {"environment_class": "production"},
        {"permissions": ["jira.write"]},
        {"endpoint": "https://jira.example.invalid"},
    ):
        model = ScriptedModel()
        out = investigate(rt, model, input=claim)
        assert out.error.code == "invalid_request" and model.calls == []
    out = investigate(rt, ScriptedModel(), input={"references": {"repositories": ["https://x/y"]}})
    assert out.error.code == "invalid_request"


def test_telemetry_for_an_investigation_has_no_source_content(rt):
    telemetry = RecordingTelemetry()
    model = ScriptedModel(
        tool_step("jira_get_issue", **JIRA), final_step(findings=[finding("ev-1")])
    )
    investigate(rt, model, telemetry=telemetry)
    assert BUSINESS_CANARY not in json.dumps([telemetry.events, telemetry.metrics])


def test_source_contains_no_initiative_specific_workflow_logic():
    package = Path(__file__).resolve().parents[1] / "src/ai_dlc/application/capability_agents"
    forbidden = re.compile(
        r"\b(pos|point[- ]of[- ]sale|cashier|checkout|storefront|retail|till)\b", re.IGNORECASE
    )
    for path in package.glob("*.py"):
        assert not forbidden.search(path.read_text()), path.name
    assert GOVERNED_PERMISSIONS
