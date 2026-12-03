"""Review finding 2: every build/test result is bound to the exact content it evaluated.

The first group runs the real governed local workspace (git, subprocess executor, policy, audit).
"""

import asyncio
import subprocess

from support.capability_runtime import (
    ScriptedModel,
    ScriptedTools,
    final_step,
    invocation,
    make_services,
    settings_for,
    tool_step,
)
from support.capability_workspace import USER, A, WorkspaceRuntime

from ai_dlc.application.capability_agents.base import Bound
from ai_dlc.application.capability_agents.checks import InMemoryCheckRecordStore
from ai_dlc.application.capability_agents.contracts import ImplementationOutput
from ai_dlc.application.capability_agents.implementation import (
    ImplementationAgent,
    ImplementationExtras,
)

REPO = {"repository_id": "repo-a"}
BUILD = {**REPO, "build_profile_id": "build-one"}
PATCH_A = (
    "diff --git a/src/orders/pricing.py b/src/orders/pricing.py\n"
    "--- a/src/orders/pricing.py\n"
    "+++ b/src/orders/pricing.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def total(lines):\n"
    "-    return sum(line.price for line in lines)\n"
    "+    return round(sum(line.price for line in lines), 2)\n"
)
PATCH_B = (
    "diff --git a/tests/test_pricing.py b/tests/test_pricing.py\n"
    "--- a/tests/test_pricing.py\n"
    "+++ b/tests/test_pricing.py\n"
    "@@ -1,5 +1,5 @@\n"
    " from orders.pricing import total\n"
    " \n"
    " \n"
    " def test_total():\n"
    "-    assert total([]) == 0\n"
    "+    assert total([]) == 0.0\n"
)
NEW_FILE = (
    "diff --git a/src/orders/extra.py b/src/orders/extra.py\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    "+++ b/src/orders/extra.py\n"
    "@@ -0,0 +1 @@\n"
    "+EXTRA = 1\n"
)


def implement(tmp_path, steps, *, checks=None, capture=None):
    rt = WorkspaceRuntime(tmp_path)
    model = ScriptedModel(*steps)
    services = make_services(
        model,
        None,
        settings=settings_for(A.initiative.id),
        bind=rt.binder(model, extras=ImplementationExtras(checks=checks)),
    )
    out = asyncio.run(
        ImplementationAgent(services).execute(
            invocation(objective="change", repository_id="repo-a"), context=rt.context()
        )
    )
    return rt, ImplementationOutput.model_validate(out.output)


def done():
    return final_step(changes=[{"path": "src/orders/pricing.py", "summary": "round"}])


def patch(text):
    return tool_step("workspace_apply_patch", **REPO, patch=text)


def checks_for(body):
    return [(v.kind, v.status, v.applies_to_final, v.verified) for v in body.validation]


def test_checks_for_patch_a_do_not_validate_the_final_content_after_patch_b(tmp_path):
    steps = [
        tool_step("workspace_prepare", **REPO),
        patch(PATCH_A),
        tool_step("workspace_build", **BUILD),
        tool_step("workspace_test", **BUILD),
        patch(PATCH_B),
        done(),
    ]
    _, body = implement(tmp_path, steps, checks=InMemoryCheckRecordStore())
    assert {c.path for c in body.changes} == {"src/orders/pricing.py", "tests/test_pricing.py"}
    # Both ran and passed, are kept as history, and are explicitly stale for the final content.
    assert checks_for(body) == [("build", "passed", False, True), ("test", "passed", False, True)]
    identities = {v.content_identity for v in body.validation}
    assert len(identities) == 1 and body.content_identity not in identities


def test_rerunning_after_patch_b_validates_only_the_rerun(tmp_path):
    steps = [
        tool_step("workspace_prepare", **REPO),
        patch(PATCH_A),
        tool_step("workspace_build", **BUILD),
        patch(PATCH_B),
        tool_step("workspace_build", **BUILD),
        tool_step("workspace_test", **BUILD),
        done(),
    ]
    _, body = implement(tmp_path, steps, checks=InMemoryCheckRecordStore())
    assert checks_for(body) == [
        ("build", "passed", False, True),  # evaluated patch A only
        ("build", "passed", True, True),
        ("test", "passed", True, True),
    ]
    assert body.validation[0].content_identity != body.validation[1].content_identity
    assert body.validation[1].content_identity == body.content_identity


def test_an_untracked_new_file_changes_the_identity_and_is_reported(tmp_path):
    steps = [
        tool_step("workspace_prepare", **REPO),
        tool_step("workspace_build", **BUILD),
        patch(NEW_FILE),
        done(),
    ]
    _, body = implement(tmp_path, steps, checks=InMemoryCheckRecordStore())
    assert "src/orders/extra.py" in {c.path for c in body.changes}
    assert body.workspace_state == "changed"
    assert checks_for(body) == [("build", "passed", False, True)]  # the build predates the file


def test_without_a_check_store_results_are_reported_but_never_verified(tmp_path):
    steps = [
        tool_step("workspace_prepare", **REPO),
        patch(PATCH_A),
        tool_step("workspace_build", **BUILD),
        done(),
    ]
    _, body = implement(tmp_path, steps, checks=None)
    assert checks_for(body) == [("build", "passed", False, False)]
    assert body.validation[0].record_id is None
    assert any("unverified" in u.statement for u in body.uncertainties)


def test_a_check_store_that_cannot_persist_never_yields_a_verified_pass(tmp_path):
    class Down:
        async def put_many(self, records):
            raise RuntimeError("store down")

        async def get_many(self, initiative_id, ids):
            return {}

    steps = [
        tool_step("workspace_prepare", **REPO),
        patch(PATCH_A),
        tool_step("workspace_build", **BUILD),
        done(),
    ]
    _, body = implement(tmp_path, steps, checks=Down())
    assert checks_for(body) == [("build", "passed", False, False)]
    assert any("could not be persisted" in u.statement for u in body.uncertainties)


def prepared_workspace(tmp_path):
    rt = WorkspaceRuntime(tmp_path)
    model = ScriptedModel(tool_step("workspace_prepare", **REPO), done())
    services = make_services(
        model, None, settings=settings_for(A.initiative.id), bind=rt.binder(model)
    )
    asyncio.run(
        ImplementationAgent(services).execute(
            invocation(objective="x", repository_id="repo-a"), context=rt.context()
        )
    )
    world = rt.world
    record = world.manager.get(world.key(A, "task-one"), USER.subject_id)
    return world.executor, record


def git(record, *args):
    subprocess.run(["git", *args], cwd=record.root, check=True, capture_output=True)


def test_the_identity_covers_unstaged_staged_untracked_and_head_changes(tmp_path):
    executor, record = prepared_workspace(tmp_path)
    identity = lambda: executor.content_identity(record, 30)  # noqa: E731
    clean = identity()
    assert identity() == clean  # deterministic
    pricing = record.root / "src/orders/pricing.py"
    original = pricing.read_text()
    pricing.write_text(original + "# unstaged\n")
    unstaged = identity()
    git(record, "add", "src/orders/pricing.py")
    staged = identity()
    (record.root / "new_file.py").write_text("X = 1\n")
    untracked = identity()
    (record.root / "new_file.py").write_text("X = 2\n")
    untracked_edited = identity()
    git(record, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qam", "c")
    committed = identity()
    assert len({clean, unstaged, staged, untracked, untracked_edited, committed}) == 6
    (record.root / "new_file.py").unlink()
    pricing.write_text(original)
    git(record, "add", "src/orders/pricing.py")
    assert identity() != clean  # HEAD moved, so the same bytes are not the same revision


def test_a_command_that_changes_relevant_content_is_reported_as_mutating(tmp_path):
    executor, record = prepared_workspace(tmp_path)
    ran = executor.run_configured(
        record, "build", ("python", "-c", "open('generated.txt','w').write('x')"), ".", 30
    )
    assert ran.success and ran.content_before != ran.content_after
    quiet = executor.run_configured(record, "test", ("python", "-c", "pass"), ".", 30)
    assert quiet.content_before == quiet.content_after == executor.content_identity(record, 30)


def test_a_mutating_validation_command_does_not_validate_the_result(tmp_path):
    raw = lambda before, after: {  # noqa: E731
        "repository_id": "repo-a", "operation": "build", "exit_code": 0, "success": True,
        "duration_ms": 1, "stdout": "", "stderr": "", "stdout_truncated": False,
        "stderr_truncated": False, "build_profile_id": "build-one",
        "content_before": before, "content_after": after,
    }  # fmt: skip
    final, other = "1" * 64, "2" * 64
    tools = ScriptedTools(
        {
            "workspace_build": raw(other, final),  # changed content while running
            "workspace_test": raw(final, final),
            "workspace_diff": {
                "repository_id": "repo-a", "patch": "p", "changed_files": ["a.py"],
                "omitted_file_count": 0, "truncated": False, "untracked_files": [],
                "content_identity": final,
            },
        }
    )  # fmt: skip
    body = run_with_tools(tools)
    assert [(v.kind, v.mutated_content, v.applies_to_final) for v in body.validation] == [
        ("build", True, False),
        ("test", False, True),
    ]


def test_another_profile_or_a_missing_identity_never_counts_for_the_final_content(tmp_path):
    ident = "3" * 64
    raw = lambda profile: {  # noqa: E731
        "repository_id": "repo-a", "operation": "test", "exit_code": 0, "success": True,
        "duration_ms": 1, "stdout": "", "stderr": "", "stdout_truncated": False,
        "stderr_truncated": False, "build_profile_id": profile,
        "content_before": ident, "content_after": ident,
    }  # fmt: skip
    diff = lambda identity: {  # noqa: E731
        "repository_id": "repo-a", "patch": "p", "changed_files": ["a.py"],
        "omitted_file_count": 0, "truncated": False, "untracked_files": [],
        "content_identity": identity,
    }  # fmt: skip
    other_profile = run_with_tools(
        ScriptedTools({"workspace_test": raw("some-other-profile"), "workspace_diff": diff(ident)})
    )
    assert other_profile.validation[0].applies_to_final is False
    no_identity = run_with_tools(
        ScriptedTools({"workspace_test": raw("build-one"), "workspace_diff": diff(None)})
    )
    assert no_identity.validation[0].applies_to_final is False


def run_with_tools(tools):
    store = InMemoryCheckRecordStore()
    model = ScriptedModel(
        tool_step("workspace_build", **BUILD), tool_step("workspace_test", **BUILD), done()
    )
    from support.capability_workspace import USER as _  # noqa: F401

    services = make_services(
        model,
        None,
        settings=settings_for(A.initiative.id),
        bind=lambda ctx: Bound(
            tools=tools,
            model=model,
            profile=A,
            initiative_revision=1,
            extras=ImplementationExtras(checks=store),
        ),
    )
    rt_context = make_context()
    out = asyncio.run(
        ImplementationAgent(services).execute(
            invocation(objective="x", repository_id="repo-a"), context=rt_context
        )
    )
    return ImplementationOutput.model_validate(out.output)


def make_context():
    import tempfile
    from pathlib import Path

    directory = Path(tempfile.mkdtemp())
    return WorkspaceRuntime(directory).context()


def test_provenance_survives_publication_and_fresh_adapter_instances(tmp_path):
    """Implementation writes records through one DynamoDB adapter; Verification, built later with
    a different adapter instance over the same table, trusts exactly those records."""
    import test_verification_agent as tv
    from support.operational import TABLE, OperationalWorld
    from test_local_workspace import make_profile
    from test_verification_agent import Artifacts, Rig, judge

    from ai_dlc.adapters.capability_agents.dynamodb import DynamoDbCheckRecordStore
    from ai_dlc.application.capability_agents.artifacts import ArtifactSnapshot
    from ai_dlc.application.capability_agents.contracts import VerificationOutput

    gov_initiative = tv.initiative_id()
    shared = make_profile(gov_initiative, "repo-a")  # same initiative as the reviewer's context
    client = OperationalWorld(profiles=(A,)).client
    writer = DynamoDbCheckRecordStore(client, TABLE)
    rt = WorkspaceRuntime(tmp_path, profiles=(shared,))
    context = rt.context(shared)
    model = ScriptedModel(
        tool_step("workspace_prepare", **REPO),
        patch(PATCH_A),
        tool_step("workspace_build", **BUILD),
        tool_step("workspace_test", **BUILD),
        done(),
    )
    services = make_services(
        model,
        None,
        settings=settings_for(gov_initiative),
        bind=rt.binder(model, extras=ImplementationExtras(checks=writer)),
    )
    out = asyncio.run(
        ImplementationAgent(services).execute(
            invocation(objective="change", repository_id="repo-a"), context=context
        )
    )
    body = ImplementationOutput.model_validate(out.output)
    assert all(v.applies_to_final and v.verified for v in body.validation)

    reader = DynamoDbCheckRecordStore(client, TABLE)  # a fresh instance, as another worker
    assert reader is not writer
    snapshot = ArtifactSnapshot(
        artifact_id="impl-1", kind="implementation_result", status="published", sha256="b" * 64,
        approved=False, text=body.model_dump_json(), prior_attempts=0, predecessor_ids=(),
        revision=1, store_id="artifact-store", producer_status="verified",
        producer_capability="implementation",
        lineage_execution_id=context.session_id or context.request_id,
    )  # fmt: skip
    rig = Rig()
    rig.extra_checks = reader
    verified = rig.run([judge()], artifacts=Artifacts(snapshot))
    result = VerificationOutput.model_validate(verified.output)
    if result.verdict != "pass":  # records are scoped by initiative; align the verifier's context
        raise AssertionError((result.verdict, [c.detail for c in result.checks]))
    assert [c.status for c in result.checks] == ["passed", "passed"]
