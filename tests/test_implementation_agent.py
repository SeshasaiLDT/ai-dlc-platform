"""AIDLC-71: Implementation agent working in an isolated local workspace, never a remote."""

import asyncio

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
from test_local_workspace import make_profile

from ai_dlc.application.agent_harness import ExecutionStatus
from ai_dlc.application.capability_agents.artifacts import ArtifactSnapshot
from ai_dlc.application.capability_agents.contracts import ImplementationOutput
from ai_dlc.application.capability_agents.implementation import ImplementationAgent
from ai_dlc.application.capability_agents.settings import (
    CapabilityPolicy,
    InitiativeCapabilitySettings,
)
from ai_dlc.domain.identity import Capability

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


class Artifacts:
    def __init__(self, *snapshots):
        self.by_id = {s.artifact_id: s for s in snapshots}
        self.reads = []

    async def read(self, artifact_id, context):
        self.reads.append(artifact_id)
        return self.by_id.get(artifact_id)


def snapshot(artifact_id="design-1", kind="design", approved=True, prior=0, **kw):
    fields = dict(
        artifact_id=artifact_id,
        kind=kind,
        status="published",
        sha256="a" * 64,
        approved=approved,
        text="Round totals to two decimals in orders.pricing.total.",
        prior_attempts=prior,
        predecessor_ids=(),
        revision=1,
    )
    return ArtifactSnapshot(**(fields | kw))


def implement(runtime, model, *, artifacts=None, require=False, review_ceiling=None, **input):
    policy = CapabilityPolicy(require_approved_design=require)
    settings = InitiativeCapabilitySettings(
        initiative_id=A.initiative.id,
        environment_class="non_production",
        capabilities={c: policy for c in Capability},
    )
    services = make_services(
        model,
        None,
        settings=settings,
        bind=runtime.binder(model, extras=artifacts),
        review_ceiling=review_ceiling,
    )
    data = {"objective": "round totals", "repository_id": "repo-a", **input}
    return asyncio.run(
        ImplementationAgent(services).execute(invocation(**data), context=runtime.context())
    )


@pytest.fixture
def rt(tmp_path):
    return WorkspaceRuntime(tmp_path)


def edit_steps():
    return [
        tool_step("workspace_prepare", **REPO),
        tool_step("workspace_read_file", **REPO, path="src/orders/pricing.py"),
        tool_step("workspace_apply_patch", **REPO, patch=PATCH),
        tool_step("workspace_build", **BUILD),
        tool_step("workspace_test", **BUILD),
    ]


def done(**extra):
    return final_step(
        changes=[{"path": "src/orders/pricing.py", "summary": "round totals"}], **extra
    )


def test_applies_a_change_locally_and_reads_back_the_real_diff_and_validation(rt):
    head = rt.source_head()
    model = ScriptedModel(*edit_steps(), done())
    out = implement(rt, model, artifacts=Artifacts(snapshot()), design_artifact_id="design-1")
    assert out.status is ExecutionStatus.SUCCEEDED
    body = ImplementationOutput.model_validate(out.output)
    assert body.outcome == "completed" and body.write_status == "applied_local"
    assert body.workspace_state == "changed" and body.remote_push == "not_performed"
    assert [c.path for c in body.changes] == ["src/orders/pricing.py"]
    assert "round(" in body.diff.patch and body.diff.changed_files == ("src/orders/pricing.py",)
    assert [(v.kind, v.status, v.exit_code) for v in body.validation] == [
        ("build", "passed", 0),
        ("test", "passed", 0),
    ]
    assert body.design_artifact_id == "design-1"
    assert rt.source_head() == head  # the source mirror is untouched; nothing was pushed
    assert "round(" in (rt.workspace_root() / "src/orders/pricing.py").read_text()
    assert {e.source_type for e in body.evidence} >= {"artifact", "workspace"}


def test_changes_the_model_claims_but_the_diff_does_not_show_are_dropped(rt):
    model = ScriptedModel(
        *edit_steps(),
        final_step(
            changes=[
                {"path": "src/orders/pricing.py", "summary": "round totals"},
                {"path": "src/orders/ghost.py", "summary": "never touched"},
            ]
        ),
    )
    body = ImplementationOutput.model_validate(implement(rt, model).output)
    assert [c.path for c in body.changes] == ["src/orders/pricing.py"]
    assert any("not in the workspace diff" in u.statement for u in body.uncertainties)


def test_a_failed_build_is_reported_as_failed_not_hidden(rt):
    (rt.world.mirror / "build.py").write_text("import sys\nsys.exit(3)\n")
    import subprocess

    subprocess.run(["git", "commit", "-qam", "break"], cwd=rt.world.mirror, check=True)
    model = ScriptedModel(*edit_steps()[:3], tool_step("workspace_build", **BUILD), done())
    body = ImplementationOutput.model_validate(implement(rt, model).output)
    assert [(v.kind, v.status, v.exit_code) for v in body.validation] == [("build", "failed", 3)]


def test_nothing_is_claimed_when_no_patch_is_applied(rt):
    model = ScriptedModel(
        tool_step("workspace_prepare", **REPO),
        final_step(changes=[{"path": "src/orders/pricing.py", "summary": "claimed only"}]),
    )
    body = ImplementationOutput.model_validate(implement(rt, model).output)
    assert body.write_status == "not_attempted" and body.workspace_state == "unchanged"
    assert body.changes == () and body.validation == ()
    assert body.outcome == "insufficient_evidence"


def test_the_repository_must_be_authorized_and_remote_writes_do_not_exist(rt):
    out = implement(rt, ScriptedModel(), repository_id="repo-b")
    assert out.error.code == "unauthorized_reference"
    model = ScriptedModel(
        tool_step("git_remote_create_pull_request", **REPO, title="x", head="a", base="b"),
        tool_step("workspace_push", **REPO),
        tool_step("workspace_prepare", **REPO),
        final_step(changes=[]),
    )
    body = ImplementationOutput.model_validate(implement(rt, model).output)
    offered = model.calls[0][1].split("Available tools:")[1].split("Final output")[0]
    assert "push" not in offered and "pull_request" not in offered and "commit" not in offered
    assert body.remote_push == "not_performed" and body.commit_sha is None


def test_a_commit_tool_is_only_offered_when_requested_and_stays_local(rt):
    model = ScriptedModel(*edit_steps()[:3], done())
    implement(rt, model, commit=True)
    offered = model.calls[0][1].split("Available tools:")[1].split("Final output")[0]
    assert "workspace_commit" in offered and "push" not in offered


def test_a_policy_denied_write_is_reported_denied_and_the_workspace_is_unchanged(tmp_path):
    from ai_dlc.application.local_workspace.models import POLICY_OPERATIONS
    from ai_dlc.application.tool_policy import GitOperation, ToolPolicy, ToolPolicyEffect

    policies = tuple(
        ToolPolicy(
            A.initiative.id,
            op,
            ToolPolicyEffect.DENY
            if op is GitOperation.LOCAL_APPLY_PATCH
            else ToolPolicyEffect.ALLOW,
        )
        for op in POLICY_OPERATIONS.values()
    )
    runtime = WorkspaceRuntime(tmp_path, profiles=(A,), policies=policies)
    model = ScriptedModel(*edit_steps()[:3], final_step(changes=[]))
    body = ImplementationOutput.model_validate(implement(runtime, model).output)
    assert body.write_status == "denied" and body.workspace_state == "unchanged"
    assert "round(" not in (runtime.workspace_root() / "src/orders/pricing.py").read_text()


def test_an_approval_gated_write_is_reported_as_needing_approval(tmp_path):
    from ai_dlc.application.local_workspace.models import POLICY_OPERATIONS
    from ai_dlc.application.tool_policy import GitOperation, ToolPolicy, ToolPolicyEffect

    gated = make_profile("initiative-alpha", "repo-a", approval=True)
    policies = tuple(
        ToolPolicy(
            gated.initiative.id,
            op,
            ToolPolicyEffect.REQUIRE_APPROVAL
            if op is GitOperation.LOCAL_APPLY_PATCH
            else ToolPolicyEffect.ALLOW,
        )
        for op in POLICY_OPERATIONS.values()
    )
    runtime = WorkspaceRuntime(tmp_path, profiles=(gated,), policies=policies)
    model = ScriptedModel(*edit_steps()[:3], final_step(changes=[]))
    settings = settings_for(gated.initiative.id)
    services = make_services(model, None, settings=settings, bind=runtime.binder(model))
    out = asyncio.run(
        ImplementationAgent(services).execute(
            invocation(objective="x", repository_id="repo-a"),
            context=runtime.context(gated),
        )
    )
    body = ImplementationOutput.model_validate(out.output)
    assert body.write_status == "approval_required" and body.workspace_state == "unchanged"
    pricing = runtime.workspace_root(gated) / "src/orders/pricing.py"
    assert "round(" not in pricing.read_text()


def test_required_design_must_exist_be_readable_and_be_approved(rt):
    refused = implement(rt, ScriptedModel(), require=True)
    assert refused.error.code == "design_approval_required"
    missing = implement(
        rt, ScriptedModel(), require=True, artifacts=Artifacts(), design_artifact_id="design-1"
    )
    assert missing.error.code == "design_unavailable"
    draft = implement(
        rt,
        ScriptedModel(),
        require=True,
        artifacts=Artifacts(snapshot(approved=False)),
        design_artifact_id="design-1",
    )
    assert draft.error.code == "design_not_approved"
    tampered = implement(
        rt,
        ScriptedModel(),
        require=True,
        artifacts=Artifacts(snapshot(content_verified=False)),
        design_artifact_id="design-1",
    )
    assert tampered.error.code == "design_unavailable"


def test_the_approved_design_reaches_the_model_as_evidence_and_is_cited(rt):
    model = ScriptedModel(*edit_steps()[:3], done())
    out = implement(
        rt,
        model,
        require=True,
        artifacts=Artifacts(snapshot()),
        design_artifact_id="design-1",
    )
    body = ImplementationOutput.model_validate(out.output)
    assert (
        "Round totals to two decimals" in model.calls[0][1] and "is approved" in model.calls[0][1]
    )
    assert body.evidence[0].source_type == "artifact" and body.evidence[0].source_id == "design-1"
    assert {c["source_id"] for c in out.metadata["citations"]} >= {"artifact:design-1"}


def test_revision_rounds_come_from_artifact_lineage_not_the_request(rt):
    prior = snapshot("impl-1", kind="implementation_result", prior=0, text="attempt 1 notes")
    model = ScriptedModel(*edit_steps()[:3], done())
    out = implement(
        rt,
        model,
        artifacts=Artifacts(prior),
        prior_attempt_artifact_id="impl-1",
        review_ceiling=3,
    )
    body = ImplementationOutput.model_validate(out.output)
    assert body.iterations.review_round == 1 and body.prior_attempt_artifact_id == "impl-1"
    assert "attempt 1 notes" in model.calls[0][1] and "revision round 1" in model.calls[0][1]
    wrong_kind = implement(
        rt,
        ScriptedModel(),
        artifacts=Artifacts(snapshot("d", kind="design")),
        prior_attempt_artifact_id="d",
    )
    assert wrong_kind.error.code == "prior_attempt_unavailable"


def test_revisions_stop_at_the_initiatives_review_ceiling(rt):
    exhausted = snapshot("impl-3", kind="implementation_result", prior=2)
    out = implement(
        rt,
        ScriptedModel(),
        artifacts=Artifacts(exhausted),
        prior_attempt_artifact_id="impl-3",
        review_ceiling=2,
    )
    assert out.error.code == "review_rounds_exhausted"
    assert out.error.details["review_round"] == 3
    # and the request cannot raise the ceiling
    assert (
        implement(
            rt,
            ScriptedModel(),
            artifacts=Artifacts(exhausted),
            prior_attempt_artifact_id="impl-3",
            review_ceiling=2,
            limits={"max_review_rounds": 10},
        ).error.code
        == "invalid_request"  # review rounds are not a request field at all
    )


def test_paths_commands_and_workspace_claims_in_the_request_are_rejected(rt):
    for bad in ({"workspace_root": "/tmp"}, {"command": "rm -rf /"}, {"remote": "origin"}):
        assert implement(rt, ScriptedModel(), **bad).error.code == "invalid_request"
