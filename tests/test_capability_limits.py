"""AIDLC-74: bounded iteration rules, enforced in the real execution path."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from support.capability_runtime import (
    FakeClock,
    RecordingTelemetry,
    Runtime,
    ScriptedModel,
    ScriptedTools,
    final_step,
    invocation,
    make_services,
    settings_for,
    tool_step,
)

from ai_dlc.application.agent_harness import ExecutionStatus
from ai_dlc.application.capability_agents.base import CapabilityAgent
from ai_dlc.application.capability_agents.contracts import InvestigationOutput, RequestedLimits
from ai_dlc.application.capability_agents.limits import (
    LimitOverrideError,
    LoopGovernor,
    ToolAdmission,
    resolve_limits,
)
from ai_dlc.application.capability_agents.settings import IterationLimits
from ai_dlc.domain.identity import Capability

ISSUE = {"issue_key": "ALPHA-1", "project_key": "ALPHA"}
ISSUE_DATA = {"kind": "issue", "issue_key": "ALPHA-1", "summary": "checkout fails"}
FINDING = {
    "finding_id": "f1",
    "statement": "checkout fails",
    "confidence": "high",
    "evidence_ids": ["ev-1"],
}


class ProbeAgent(CapabilityAgent):
    """A minimal agent on the shared engine, used to exercise limits independent of any one."""

    capability = Capability.INVESTIGATION
    system_prompt = "Investigate."
    tool_names = ("jira_get_issue", "jira_search_issues", "knowledge_search")


def run(runtime, model, tools=None, *, limits=None, context=None, input=None, **kw):
    settings = settings_for(runtime.initiative_id, limits=limits, **kw.pop("settings", {}))
    telemetry = kw.get("telemetry")
    services = make_services(
        model,
        tools
        or ScriptedTools({"jira_get_issue": ISSUE_DATA, "jira_search_issues": {"issues": []}}),
        settings=settings,
        **kw,
    )
    del telemetry
    agent = ProbeAgent(services)
    return asyncio.run(
        agent.execute(invocation(**(input or {})), context=context or runtime.context())
    )


@pytest.fixture
def rt():
    return Runtime()


def test_resolve_limits_only_tightens_and_review_ceiling_bounds_rounds():
    trusted = IterationLimits(max_reasoning_steps=6, max_tool_calls=5, max_repair_attempts=2)
    tight = resolve_limits(trusted, RequestedLimits(max_tool_calls=2, max_reasoning_steps=6))
    assert (tight.max_tool_calls, tight.max_reasoning_steps) == (2, 6)
    assert resolve_limits(trusted, RequestedLimits()) == trusted
    for bad in (
        RequestedLimits(max_reasoning_steps=7),
        RequestedLimits(max_tool_calls=6),
        RequestedLimits(max_repair_attempts=3),
    ):
        with pytest.raises(LimitOverrideError):
            resolve_limits(trusted, bad)
    assert resolve_limits(trusted, RequestedLimits(), review_ceiling=1).max_review_rounds == 1
    assert (
        resolve_limits(
            IterationLimits(max_review_rounds=1), RequestedLimits(), review_ceiling=5
        ).max_review_rounds
        == 1
    )


def test_limits_have_hard_ceilings_no_configuration_can_exceed():
    for field, over in (
        ("max_reasoning_steps", 51),
        ("max_tool_calls", 101),
        ("max_repair_attempts", 4),
        ("max_review_rounds", 11),
        ("max_repeated_calls", 4),
        ("max_reasoning_steps", 0),
    ):
        with pytest.raises(ValueError):
            IterationLimits(**{field: over})


def test_governor_meters_every_loop_and_never_goes_past_a_limit(rt):
    clock = FakeClock()
    gov = LoopGovernor(
        IterationLimits(max_reasoning_steps=2, max_tool_calls=1, max_repair_attempts=1),
        rt.context(),
        clock=clock,
    )
    assert gov.begin_reasoning() is None and gov.begin_reasoning() is None
    assert gov.begin_reasoning() == "reasoning_steps" and gov.reasoning_steps == 2
    gov2 = LoopGovernor(
        IterationLimits(max_tool_calls=1, max_repair_attempts=1, max_repeated_calls=1),
        rt.context(),
        clock=clock,
    )
    assert gov2.begin_tool("a", {"x": 1}) is ToolAdmission.ALLOWED
    assert gov2.begin_tool("a", {"x": 1}) is ToolAdmission.DUPLICATE  # served, not re-run
    assert (
        gov2.begin_tool("a", {"x": 1}) is ToolAdmission.STOP and gov2.exhausted == "repeated_call"
    )
    gov3 = LoopGovernor(IterationLimits(max_tool_calls=1), rt.context(), clock=clock)
    assert gov3.begin_tool("a", {}) is ToolAdmission.ALLOWED
    assert gov3.begin_tool("b", {}) is ToolAdmission.STOP and gov3.exhausted == "tool_calls"
    gov5 = LoopGovernor(IterationLimits(max_repair_attempts=1), rt.context(), clock=clock)
    assert gov5.begin_repair() is None and gov5.begin_repair() == "repair_attempts"
    assert gov2.exhausted == "repeated_call"  # the first cause is the one reported
    gov4 = LoopGovernor(
        IterationLimits(max_review_rounds=1), rt.context(), clock=clock, review_round=1
    )
    assert gov4.review_round_allowed() is False and gov4.exhausted == "review_rounds"
    assert gov4.summary().exhausted == "review_rounds"


def test_successful_run_reports_spend_lineage_and_runtime_owned_evidence(rt):
    model = ScriptedModel(
        tool_step("jira_get_issue", **ISSUE),
        final_step(findings=[FINDING], summary="Checkout fails after the change."),
    )
    out = run(rt, model)
    assert out.status is ExecutionStatus.SUCCEEDED
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "completed"
    assert (body.iterations.reasoning_steps, body.iterations.tool_calls) == (2, 1)
    assert body.iterations.exhausted is None
    assert [e.evidence_id for e in body.evidence] == ["ev-1"]
    assert body.evidence[0].source_type == "jira" and body.evidence[0].source_id == "ALPHA-1"
    assert body.lineage.initiative_id == rt.initiative_id
    assert (body.lineage.request_id, body.lineage.trace_id, body.lineage.task_id) == (
        "req-1",
        "trace-1",
        "task-1",
    )
    assert out.metadata["citations"][0]["source_id"] == "jira:ALPHA-1"
    assert (out.request_id, out.correlation_id, out.trace_id) == ("req-1", "corr-1", "trace-1")


def test_reasoning_step_limit_returns_partial_with_the_evidence_gathered(rt):
    model = ScriptedModel(
        tool_step("jira_get_issue", **ISSUE),
        tool_step("jira_search_issues", project_key="ALPHA", text="checkout"),
    )
    tools = ScriptedTools({"jira_get_issue": ISSUE_DATA, "jira_search_issues": {"issues": [1]}})
    out = run(rt, model, tools, limits=IterationLimits(max_reasoning_steps=2))
    assert out.status is ExecutionStatus.SUCCEEDED
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "partial" and "reasoning steps" in body.partial_reason
    assert body.iterations.exhausted == "reasoning_steps" and len(body.evidence) == 2
    assert len(model.calls) == 2  # no third model call after exhaustion


def test_tool_call_limit_stops_before_the_extra_call_runs(rt):
    model = ScriptedModel(
        tool_step("jira_get_issue", **ISSUE),
        tool_step("jira_search_issues", project_key="ALPHA", text="x"),
    )
    tools = ScriptedTools({"jira_get_issue": ISSUE_DATA, "jira_search_issues": {"issues": []}})
    out = run(rt, model, tools, limits=IterationLimits(max_tool_calls=1))
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "partial" and body.iterations.exhausted == "tool_calls"
    assert [name for name, _ in tools.calls] == ["jira_get_issue"]


def test_exhaustion_with_no_evidence_is_a_clear_failure_not_an_empty_success(rt):
    model = ScriptedModel(tool_step("jira_get_issue", **ISSUE))
    tools = ScriptedTools({"jira_get_issue": ISSUE_DATA})
    out = run(rt, model, tools, limits=IterationLimits(max_tool_calls=0))
    assert out.status is ExecutionStatus.FAILED
    assert out.error.code == "iteration_limit_exhausted"
    assert out.error.details["limit"] == "tool_calls" and tools.calls == []


def test_repair_limit_is_enforced_and_a_repair_within_it_succeeds(rt):
    bad = ScriptedModel("not json", "still {not json", "never reached")
    out = run(rt, bad, limits=IterationLimits(max_repair_attempts=1))
    assert out.status is ExecutionStatus.FAILED
    assert out.error.code == "iteration_limit_exhausted"
    assert out.error.details["limit"] == "repair_attempts" and len(bad.calls) == 2
    good = ScriptedModel(
        "not json", tool_step("jira_get_issue", **ISSUE), final_step(findings=[FINDING])
    )
    out = run(rt, good, limits=IterationLimits(max_repair_attempts=1))
    body = InvestigationOutput.model_validate(out.output)
    assert body.iterations.repair_attempts == 1 and body.outcome == "completed"


def test_zero_repair_attempts_means_malformed_output_fails_immediately(rt):
    model = ScriptedModel("garbage", "never")
    out = run(rt, model, limits=IterationLimits(max_repair_attempts=0))
    assert out.status is ExecutionStatus.FAILED and out.error.code == "model_output_invalid"
    assert len(model.calls) == 1


def test_a_final_answer_citing_unobserved_evidence_is_rejected_then_repaired_within_limits(rt):
    forged = {**FINDING, "evidence_ids": ["ev-9"]}
    model = ScriptedModel(
        tool_step("jira_get_issue", **ISSUE),
        final_step(findings=[forged]),
        final_step(findings=[FINDING]),
    )
    out = run(rt, model)
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "completed" and body.iterations.repair_attempts == 1
    assert "unknown evidence IDs" in model.calls[2][1]

    stubborn = ScriptedModel(
        tool_step("jira_get_issue", **ISSUE), final_step(findings=[forged]), repeat_last=True
    )
    out = run(rt, stubborn, limits=IterationLimits(max_repair_attempts=1))
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "partial" and body.iterations.exhausted == "repair_attempts"
    assert body.findings == ()  # the forged finding is never returned


def test_self_referential_loop_is_cut_off_after_the_tolerated_repeat(rt):
    model = ScriptedModel(tool_step("jira_get_issue", **ISSUE), repeat_last=True)
    tools = ScriptedTools({"jira_get_issue": ISSUE_DATA})
    out = run(rt, model, tools, limits=IterationLimits(max_reasoning_steps=50, max_tool_calls=50))
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "partial" and body.iterations.exhausted == "repeated_call"
    assert len(tools.calls) == 1  # the tool ran once, however often it was requested
    assert len(model.calls) == 3 and "already requested" in model.calls[2][1]


def test_even_a_perpetually_valid_looping_model_cannot_run_past_the_step_limit(rt):
    counter = iter(range(10_000))
    model = ScriptedModel(
        lambda _ctx: tool_step("jira_search_issues", project_key="ALPHA", text=str(next(counter))),
        repeat_last=True,
    )
    tools = ScriptedTools({"jira_search_issues": {"issues": [1]}})
    out = run(rt, model, tools, limits=IterationLimits(max_reasoning_steps=5, max_tool_calls=50))
    body = InvestigationOutput.model_validate(out.output)
    assert len(model.calls) == 5 and body.iterations.exhausted == "reasoning_steps"


def test_request_may_tighten_but_never_loosen_trusted_limits(rt):
    model = ScriptedModel(tool_step("jira_get_issue", **ISSUE))
    out = run(
        rt,
        model,
        limits=IterationLimits(max_tool_calls=2),
        input={"limits": {"max_tool_calls": 9}},
    )
    assert out.status is ExecutionStatus.FAILED and out.error.code == "limit_override_rejected"
    assert out.error.details == {"field": "max_tool_calls"} and model.calls == []
    tight = ScriptedModel(
        tool_step("jira_get_issue", **ISSUE),
        tool_step("jira_search_issues", project_key="ALPHA", text="x"),
    )
    out = run(
        rt,
        tight,
        limits=IterationLimits(max_tool_calls=5),
        input={"limits": {"max_tool_calls": 1}},
    )
    assert InvestigationOutput.model_validate(out.output).iterations.exhausted == "tool_calls"


def test_review_round_ceiling_comes_from_trusted_policy_not_the_request(rt):
    class Revising(ProbeAgent):
        def review_round_start(self, parsed):
            return 2

        async def prepare(self, parsed, context, bound, governor, io):
            from ai_dlc.application.capability_agents.base import Prepared

            if not governor.review_round_allowed():
                from ai_dlc.application.capability_agents.base import failure

                return Prepared(
                    failure=failure(
                        context,
                        "iteration_limit_exhausted",
                        details={"limit": "review_rounds"},
                    )
                )
            return Prepared()

    services = make_services(
        ScriptedModel(), ScriptedTools(), settings=settings_for(rt.initiative_id), review_ceiling=2
    )
    out = asyncio.run(Revising(services).execute(invocation(), context=rt.context()))
    assert out.error.code == "iteration_limit_exhausted"
    assert out.error.details["limit"] == "review_rounds"


def test_deadline_ends_the_run_with_the_partial_evidence_preserved(rt):
    # The harness executor reads the wall clock, so anchor the fake clock to it.
    clock = FakeClock(datetime.now(UTC))
    context = rt.context(deadline=clock.now + timedelta(minutes=5))

    def expire(args, ctx):
        clock.advance(600)  # the tool call takes the run past its deadline
        return ISSUE_DATA

    model = ScriptedModel(tool_step("jira_get_issue", **ISSUE), final_step(findings=[FINDING]))
    out = run(rt, model, ScriptedTools({"jira_get_issue": expire}), context=context, clock=clock)
    assert out.status is ExecutionStatus.TIMED_OUT and out.error.code == "deadline_exceeded"
    assert out.error.details["partial_evidence"][0]["source_id"] == "ALPHA-1"
    assert len(model.calls) == 1


def test_cancellation_stops_before_the_next_step_and_keeps_partial_evidence(rt):
    context = rt.context()

    def cancel(args, ctx):
        context.cancellation_event.set()
        return ISSUE_DATA

    model = ScriptedModel(tool_step("jira_get_issue", **ISSUE), final_step(findings=[FINDING]))
    out = run(rt, model, ScriptedTools({"jira_get_issue": cancel}), context=context)
    assert out.status is ExecutionStatus.CANCELLED and out.error.code == "cancelled"
    assert len(out.error.details["partial_evidence"]) == 1 and len(model.calls) == 1


def test_a_run_cancelled_before_it_starts_makes_no_model_or_tool_call(rt):
    context = rt.context()
    context.cancellation_event.set()
    model, tools = ScriptedModel(), ScriptedTools({"jira_get_issue": ISSUE_DATA})
    out = run(rt, model, tools, context=context)
    assert out.status is ExecutionStatus.CANCELLED
    assert model.calls == [] and tools.calls == []


def test_tools_outside_the_catalog_or_trusted_allow_list_are_never_executed(rt):
    model = ScriptedModel(
        tool_step("workspace_apply_patch", repository_id="repo-a", patch="x"),
        tool_step("jira_search_issues", project_key="ALPHA", text="y"),
        final_step(findings=[], summary="nothing found"),
    )
    tools = ScriptedTools(
        {
            "workspace_apply_patch": {"x": 1},
            "jira_get_issue": ISSUE_DATA,
            "jira_search_issues": {"issues": []},
        }
    )
    out = run(
        rt,
        model,
        tools,
        settings={"allowed_tools": frozenset({"jira_get_issue"})},
    )
    assert [name for name, _ in tools.calls] == []  # search was not on the trusted allow-list
    body = InvestigationOutput.model_validate(out.output)
    assert body.outcome == "insufficient_evidence"


def test_unknown_input_fields_including_delegation_requests_are_rejected(rt):
    for field in (
        {"delegate_to": "investigation-agent"},
        {"agent_id": "x"},
        {"initiative_id": "y"},
    ):
        model = ScriptedModel()
        out = run(rt, model, input=field)
        assert out.status is ExecutionStatus.FAILED and out.error.code == "invalid_request"
        assert model.calls == []


def test_capability_agents_have_no_delegation_port():
    import inspect

    from ai_dlc.application.capability_agents.base import AgentServices

    assert "delegat" not in " ".join(inspect.signature(AgentServices).parameters)
    assert not hasattr(ProbeAgent, "delegate")


def test_telemetry_carries_counts_and_names_but_never_content(rt):
    telemetry = RecordingTelemetry()
    canary = "SECRET-PROMPT-CANARY"
    model = ScriptedModel(
        tool_step("jira_get_issue", **ISSUE), final_step(findings=[FINDING], summary=canary)
    )
    tools = ScriptedTools({"jira_get_issue": {**ISSUE_DATA, "summary": canary}})
    out = run(rt, model, tools, telemetry=telemetry, input={"objective": canary})
    assert out.status is ExecutionStatus.SUCCEEDED
    assert "capability.investigation.completed" in telemetry.events
    assert ("capability.tool_calls", 1) in telemetry.metrics
    assert canary not in json.dumps([telemetry.events, telemetry.metrics, telemetry.errors])


def test_exhaustion_is_reported_through_telemetry(rt):
    telemetry = RecordingTelemetry()
    model = ScriptedModel(tool_step("jira_get_issue", **ISSUE), repeat_last=True)
    run(rt, model, telemetry=telemetry, limits=IterationLimits(max_tool_calls=0))
    assert "capability.limit_exhausted.tool_calls" in telemetry.events
    assert ("capability.limit_exhausted", 1) in telemetry.metrics
    assert "capability.investigation.failed" in telemetry.events


def test_missing_trusted_settings_fail_closed_and_a_context_budget_failure_is_reported(rt):
    from ai_dlc.application.capability_agents.settings import StaticCapabilitySettings

    services = make_services(ScriptedModel(), ScriptedTools(), settings=settings_for("other"))
    out = asyncio.run(ProbeAgent(services).execute(invocation(), context=rt.context()))
    assert out.error.code == "configuration_missing"
    assert StaticCapabilitySettings().get("x") is None
    tiny = make_services(
        ScriptedModel(),
        ScriptedTools({"jira_get_issue": ISSUE_DATA}),
        settings=settings_for(rt.initiative_id),
        max_context_tokens=1500,
    )
    out = asyncio.run(ProbeAgent(tiny).execute(invocation(), context=rt.context()))
    assert out.status is ExecutionStatus.FAILED and out.error.code == "context_too_large"
