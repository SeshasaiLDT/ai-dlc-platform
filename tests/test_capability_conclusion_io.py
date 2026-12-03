"""Review finding 3: runtime I/O around the loop (prepare/conclude) is governed and bounded.

Real governed local workspace, real executor and governor. Only the model is scripted.
"""

import asyncio
import dataclasses

import pytest
from support.capability_runtime import (
    ScriptedModel,
    final_step,
    invocation,
    make_services,
    settings_for,
    tool_step,
)
from support.capability_workspace import A, WorkspaceRuntime

from ai_dlc.application.agent_harness import ExecutionStatus
from ai_dlc.application.capability_agents.base import Bound
from ai_dlc.application.capability_agents.checks import InMemoryCheckRecordStore
from ai_dlc.application.capability_agents.contracts import ImplementationOutput
from ai_dlc.application.capability_agents.implementation import (
    ImplementationAgent,
    ImplementationExtras,
)

REPO = {"repository_id": "repo-a"}
PATCH = (
    "diff --git a/src/orders/pricing.py b/src/orders/pricing.py\n"
    "--- a/src/orders/pricing.py\n"
    "+++ b/src/orders/pricing.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def total(lines):\n"
    "-    return sum(line.price for line in lines)\n"
    "+    return round(sum(line.price for line in lines), 2)\n"
)
BUILD = {**REPO, "build_profile_id": "build-one"}


class Spy:
    """Wraps the real governed tool provider and records every call that reaches it."""

    def __init__(self, inner, *, block=None):
        self.inner, self.calls, self.block = inner, [], block

    async def list_tools(self, *, context):
        return await self.inner.list_tools(context=context)

    async def invoke_tool(self, name, request, *, context):
        self.calls.append(name)
        if self.block == name:
            await asyncio.Event().wait()  # a provider that never answers
        return await self.inner.invoke_tool(name, request, context=context)


def run(tmp_path, steps, *, limits=None, allowed=None, block=None, io_timeout=None, context=None,
        checks=None, input=None):  # fmt: skip
    rt = WorkspaceRuntime(tmp_path)
    model = ScriptedModel(*steps)
    spy = Spy(None, block=block)
    base = rt.binder(model, extras=ImplementationExtras(checks=checks))

    def bind(ctx):
        bound = base(ctx)
        spy.inner = bound.tools
        return Bound(
            tools=spy, model=model, profile=bound.profile, initiative_revision=1,
            extras=bound.extras,
        )  # fmt: skip

    services = make_services(
        model, None, settings=settings_for(A.initiative.id, allowed_tools=allowed), bind=bind
    )
    if io_timeout is not None:
        services = dataclasses.replace(services, io_timeout_seconds=io_timeout)
    data = {"objective": "round totals", "repository_id": "repo-a", **(input or {})}
    if limits is not None:
        data["limits"] = limits
    result = asyncio.run(
        ImplementationAgent(services).execute(invocation(**data), context=context or rt.context())
    )
    return rt, result, spy


def edit_steps(*, build=True):
    steps = [
        tool_step("workspace_prepare", **REPO),
        tool_step("workspace_apply_patch", **REPO, patch=PATCH),
    ]
    return steps + ([tool_step("workspace_build", **BUILD)] if build else [])


def done():
    return final_step(changes=[{"path": "src/orders/pricing.py", "summary": "round"}])


def test_a_zero_tool_budget_is_rejected_before_any_call_or_write(tmp_path):
    _, out, spy = run(tmp_path, [], limits={"max_tool_calls": 0})
    assert out.status is ExecutionStatus.FAILED and out.error.code == "tool_budget_insufficient"
    assert spy.calls == []  # no diff, no workspace operation of any kind


def test_a_budget_too_small_for_the_mandatory_evidence_is_rejected_before_writes(tmp_path):
    _, out, spy = run(tmp_path, [], limits={"max_tool_calls": 1})
    assert out.error.code == "tool_budget_insufficient" and spy.calls == []


def test_the_final_diff_is_counted_and_the_budget_is_never_overrun(tmp_path):
    # Reserved for the runtime: final diff + one check-record write. The model gets the rest.
    steps = [*edit_steps(build=False), done()]
    _, out, spy = run(tmp_path, steps, limits={"max_tool_calls": 4})
    body = ImplementationOutput.model_validate(out.output)
    assert body.iterations.tool_calls == len(spy.calls) <= body.iterations.max_tool_calls == 4
    assert spy.calls[-1] == "workspace_diff" and body.outcome == "completed"


def test_a_model_that_wants_more_calls_than_remain_cannot_take_the_reserved_share(tmp_path):
    steps = [*edit_steps(), tool_step("workspace_test", **BUILD), done()]
    _, out, spy = run(tmp_path, steps, limits={"max_tool_calls": 4})
    body = ImplementationOutput.model_validate(out.output)
    assert len(spy.calls) <= 4 and spy.calls[-1] == "workspace_diff"
    assert body.iterations.tool_calls == len(spy.calls)
    assert body.outcome in ("partial", "completed") and body.diff is not None


def test_a_diff_the_policy_does_not_allow_is_never_requested_and_is_not_a_completion(tmp_path):
    allowed = tuple(n for n in ImplementationAgent.tool_names if n != "workspace_diff")
    _, out, spy = run(tmp_path, [*edit_steps(build=False), done()], allowed=allowed)
    body = ImplementationOutput.model_validate(out.output)
    assert "workspace_diff" not in spy.calls
    assert body.outcome == "partial" and body.workspace_state == "unverified"
    assert body.diff is None and body.changes == ()


def test_a_provider_that_never_answers_cannot_stall_the_conclusion(tmp_path):
    _, out, spy = run(tmp_path, [*edit_steps(build=False), done()], block="workspace_diff",
                      io_timeout=0.05)  # fmt: skip
    body = ImplementationOutput.model_validate(out.output)
    assert body.outcome == "partial" and body.workspace_state == "unverified"
    assert "evidence unavailable" in (body.partial_reason or "")


def test_cancellation_before_the_conclusion_is_honoured_without_a_diff(tmp_path):
    event = asyncio.Event()
    (tmp_path / "w").mkdir()
    rt = WorkspaceRuntime(tmp_path / "w")
    context = rt.context(cancellation_event=event)

    class Cancelling(ScriptedModel):
        async def invoke_model(self, role, request, *, context):
            reply = await super().invoke_model(role, request, context=context)
            if not self.replies:  # the final answer arrives, then the caller cancels
                event.set()
            return reply

    steps = [*edit_steps(build=False), done()]
    model = Cancelling(*steps)
    calls = []
    base = rt.binder(model)

    def bind(ctx):
        bound = base(ctx)
        spy = Spy(bound.tools)
        calls.append(spy)
        return Bound(tools=spy, model=model, profile=bound.profile, initiative_revision=1)

    services = make_services(model, None, settings=settings_for(A.initiative.id), bind=bind)
    out = asyncio.run(
        ImplementationAgent(services).execute(
            invocation(objective="x", repository_id="repo-a"), context=context
        )
    )
    assert out.status is ExecutionStatus.CANCELLED
    assert "workspace_diff" not in calls[0].calls


def test_an_expired_deadline_before_the_conclusion_is_honoured(tmp_path):
    from datetime import timedelta

    from support.capability_runtime import NOW

    (tmp_path / "ctx").mkdir()
    context = WorkspaceRuntime(tmp_path / "ctx").context(deadline=NOW - timedelta(seconds=1))
    (tmp_path / "x").mkdir()
    _, out, spy = run(tmp_path / "x", [done()], context=context)
    assert out.status in (ExecutionStatus.TIMED_OUT, ExecutionStatus.FAILED)
    assert "workspace_diff" not in spy.calls


def test_a_failed_read_of_final_evidence_is_never_reported_as_completed(tmp_path):
    rt = WorkspaceRuntime(tmp_path)
    model = ScriptedModel(*edit_steps(build=False), done())

    class Failing(Spy):
        async def invoke_tool(self, name, request, *, context):
            if name == "workspace_diff":
                self.calls.append(name)
                raise RuntimeError("diff backend down")
            return await super().invoke_tool(name, request, context=context)

    base = rt.binder(model)

    def bind(ctx):
        bound = base(ctx)
        return Bound(tools=Failing(bound.tools), model=model, profile=bound.profile,
                     initiative_revision=1)  # fmt: skip

    services = make_services(model, None, settings=settings_for(A.initiative.id), bind=bind)
    out = asyncio.run(
        ImplementationAgent(services).execute(
            invocation(objective="x", repository_id="repo-a"), context=rt.context()
        )
    )
    body = ImplementationOutput.model_validate(out.output)
    assert body.outcome == "partial" and body.workspace_state == "unverified"


def test_iteration_counts_include_runtime_reads_and_stay_within_limits(tmp_path):
    _, out, spy = run(tmp_path, [*edit_steps(), done()], checks=InMemoryCheckRecordStore())
    body = ImplementationOutput.model_validate(out.output)
    # prepare + apply_patch + build (model) plus the mandatory final diff, plus the record write.
    assert body.iterations.tool_calls == len(spy.calls) + 1  # + the check-record write
    assert body.iterations.tool_calls <= body.iterations.max_tool_calls


@pytest.mark.parametrize("field", ["max_tool_calls"])
def test_a_request_cannot_raise_the_budget(tmp_path, field):
    _, out, _ = run(tmp_path, [], limits={field: 500})
    assert out.status is ExecutionStatus.FAILED
