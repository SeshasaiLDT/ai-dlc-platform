"""AIDLC-69: Change Impact agent over initiative architecture context."""

import asyncio
import json

import pytest
from support.capability_runtime import (
    GovernedRuntime,
    ScriptedModel,
    chunk,
    final_step,
    invocation,
    make_services,
    settings_for,
    tool_step,
)
from support.capability_samples import investigation_output

from ai_dlc.application.agent_harness import ExecutionStatus
from ai_dlc.application.capability_agents.change_impact import ChangeImpactAgent
from ai_dlc.application.capability_agents.contracts import DIMENSIONS, ChangeImpactOutput
from ai_dlc.application.capability_agents.settings import IterationLimits

CHANGE = "Rename the order total field and change how totals are rounded."


def coverage(assessed=(), reason="no information was available"):
    return [
        {
            "dimension": d,
            "status": "assessed" if d in assessed else "not_assessed",
            "reason": None if d in assessed else reason,
        }
        for d in DIMENSIONS
    ]


def impact(dimension, support, *ids, subject="orders", severity="medium"):
    return {
        "dimension": dimension,
        "subject": subject,
        "assessment": f"{dimension} is affected",
        "severity": severity,
        "support": support,
        "evidence_ids": list(ids),
    }


def assess(runtime, model, *, environment="non_production", input=None, **kw):
    services = make_services(
        model,
        runtime.tools,
        settings=settings_for(runtime.initiative_id, environment=environment, **kw),
    )
    data = {"change_description": CHANGE, **(input or {})}
    return asyncio.run(
        ChangeImpactAgent(services).execute(invocation(**data), context=runtime.context())
    )


@pytest.fixture
def rt():
    runtime = GovernedRuntime()
    runtime.store.rows.extend(
        [
            chunk(
                runtime.initiative_id,
                "architecture",
                "Orders publishes totals to the billing API and the reporting export.",
                document_id="adr-orders",
            ),
        ]
    )
    return runtime


def test_assesses_available_dimensions_and_states_the_rest_with_reasons(rt):
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="order total"),
        tool_step("jira_get_issue", project_key="ALPHA", issue_key="ALPHA-1"),
        final_step(
            impacts=[
                impact("api", "supported", "ev-1", subject="billing API"),
                impact("downstream", "inferred", "ev-1", subject="reporting export"),
                impact("data", "unknown", subject="order table"),
            ],
            coverage=coverage({"api", "downstream", "data"}),
            missing_context=["No data model was provided"],
        ),
    )
    out = assess(rt, model)
    assert out.status is ExecutionStatus.SUCCEEDED
    body = ChangeImpactOutput.model_validate(out.output)
    assert body.outcome == "completed"
    assert sorted(c.dimension for c in body.coverage) == sorted(DIMENSIONS)
    assert {i.support for i in body.impacts} == {"supported", "inferred", "unknown"}
    unknown = next(i for i in body.impacts if i.support == "unknown")
    assert unknown.evidence_ids == ()  # an unknown is not dressed up with a citation
    assert [c.reason for c in body.coverage if c.status == "not_assessed"]
    assert body.missing_context == ("No data model was provided",)


def test_architecture_context_comes_from_the_initiatives_own_knowledge_sources(rt):
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="order total"),
        final_step(impacts=[impact("api", "supported", "ev-1")], coverage=coverage({"api"})),
    )
    out = assess(rt, model)
    body = ChangeImpactOutput.model_validate(out.output)
    assert (
        body.evidence[0].source_type == "knowledge" and body.evidence[0].source_id == "architecture"
    )
    assert "billing API" in model.calls[1][1]  # the retrieved design text reached the model
    assert dict(rt.store.queries[0].required_filters)["initiative_id"] == rt.initiative_id
    assert "knowledge_sources" in model.calls[0][1] and "architecture" in model.calls[0][1]


def test_a_second_initiative_uses_its_own_architecture_with_no_agent_change():
    beta = GovernedRuntime(index=1)
    beta.store.rows.append(chunk(beta.initiative_id, "architecture", "Field crews sync offline."))
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="sync"),
        final_step(
            impacts=[impact("operational", "supported", "ev-1", subject="offline sync")],
            coverage=coverage({"operational"}),
        ),
    )
    body = ChangeImpactOutput.model_validate(assess(beta, model, environment="production").output)
    assert body.lineage.initiative_id == "initiative-beta"
    assert body.lineage.environment_class == "production"
    assert body.impacts[0].dimension == "operational"


def test_no_evidence_means_unknown_not_a_confident_conclusion(rt):
    rt.store.rows.clear()
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="totals"),
        final_step(impacts=[], coverage=coverage(), missing_context=["No architecture material"]),
    )
    body = ChangeImpactOutput.model_validate(assess(rt, model).output)
    assert body.outcome == "insufficient_evidence" and body.impacts == ()
    assert body.sources[0].status == "empty"
    assert body.missing_context


def test_a_supported_impact_without_evidence_is_rejected_and_repaired(rt):
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="totals"),
        final_step(impacts=[impact("api", "supported")], coverage=coverage({"api"})),
        final_step(impacts=[impact("api", "supported", "ev-1")], coverage=coverage({"api"})),
    )
    body = ChangeImpactOutput.model_validate(assess(rt, model).output)
    assert body.iterations.repair_attempts == 1
    assert body.impacts[0].evidence_ids == ("ev-1",)
    assert "cite evidence" in model.calls[2][1]


def test_an_impact_in_a_dimension_the_agent_did_not_assess_is_rejected(rt):
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="totals"),
        final_step(impacts=[impact("data", "supported", "ev-1")], coverage=coverage({"api"})),
        final_step(impacts=[impact("api", "supported", "ev-1")], coverage=coverage({"api"})),
    )
    body = ChangeImpactOutput.model_validate(assess(rt, model).output)
    assert [i.dimension for i in body.impacts] == ["api"]


def test_denied_and_unavailable_sources_are_attributed_and_surface_as_uncertainty(rt):
    model = ScriptedModel(
        tool_step("jira_get_issue", project_key="BETA", issue_key="BETA-1"),
        tool_step("knowledge_search", source="architecture", query="totals"),
        final_step(impacts=[impact("api", "supported", "ev-1")], coverage=coverage({"api"})),
    )
    body = ChangeImpactOutput.model_validate(assess(rt, model).output)
    assert {(s.source_id, s.status) for s in body.sources} == {
        ("BETA-1", "denied"),
        ("architecture", "consulted"),
    }
    assert any(u.reason == "source_denied" for u in body.uncertainties)


def test_limit_exhaustion_is_partial_and_every_dimension_is_marked_not_assessed(rt):
    model = ScriptedModel(
        tool_step("knowledge_search", source="architecture", query="totals"),
        tool_step("jira_get_issue", project_key="ALPHA", issue_key="ALPHA-1"),
    )
    out = assess(rt, model, limits=IterationLimits(max_tool_calls=1))
    body = ChangeImpactOutput.model_validate(out.output)
    assert body.outcome == "partial" and body.impacts == ()
    assert {c.status for c in body.coverage} == {"not_assessed"}
    assert body.evidence[0].source_id == "architecture"  # the gathered evidence is kept


def test_upstream_investigation_is_context_and_must_be_a_valid_investigation_output(rt):
    upstream = investigation_output()
    model = ScriptedModel(
        final_step(impacts=[], coverage=coverage(), missing_context=["nothing read"])
    )
    out = assess(rt, model, input={"investigation": upstream})
    assert out.status is ExecutionStatus.SUCCEEDED
    prompt = model.calls[0][1]
    assert "unverified" in prompt and '"statement": "cause"' in prompt
    forged = {**upstream, "findings": [{"finding_id": "x", "statement": "s", "confidence": "high"}]}
    refused = assess(rt, ScriptedModel(), input={"investigation": forged})
    assert refused.error.code == "invalid_request"
    # the upstream evidence is not copied into this agent's own ledger
    assert ChangeImpactOutput.model_validate(out.output).evidence == ()


def test_change_impact_cannot_write_and_cannot_be_told_to(rt):
    model = ScriptedModel(
        tool_step("jira_create_issue", project_key="ALPHA", issue_type="Task", summary="x"),
        final_step(impacts=[], coverage=coverage()),
    )
    out = assess(rt, model)
    assert rt.world.calls() == [] and out.status is ExecutionStatus.SUCCEEDED
    assert "create" not in model.calls[0][1].split("Available tools:")[1].split("Final output")[0]
    assert json.dumps(out.output).count("jira_create_issue") == 0
