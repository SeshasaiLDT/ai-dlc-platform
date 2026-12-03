"""AIDLC-70: read-only Code Analysis agent in a real isolated task workspace."""

import asyncio
import copy
import json

import pytest
from support.capability_runtime import (
    ScriptedModel,
    final_step,
    invocation,
    make_services,
    settings_for,
    tool_step,
)
from support.capability_workspace import SOURCE_FILES, A, WorkspaceRuntime
from test_local_workspace import make_profile

from ai_dlc.application.agent_harness import ExecutionStatus
from ai_dlc.application.capability_agents.code_analysis import CodeAnalysisAgent
from ai_dlc.application.capability_agents.contracts import CodeAnalysisOutput

REPO = {"repository_id": "repo-a"}


def analyse(runtime, model, *, profile=A, input=None, environment="non_production", **kw):
    services = make_services(
        model,
        None,
        settings=settings_for(profile.initiative.id, environment=environment, **kw),
        bind=runtime.binder(model),
    )
    data = {"objective": "find what the pricing change touches", **(input or {})}
    return asyncio.run(
        CodeAnalysisAgent(services).execute(invocation(**data), context=runtime.context(profile))
    )


def file_claim(path, *ids, reason="uses the pricing function"):
    return {"path": path, "repository_id": "repo-a", "reason": reason, "evidence_ids": list(ids)}


@pytest.fixture
def rt(tmp_path):
    return WorkspaceRuntime(tmp_path)


def browse():
    return [
        tool_step("workspace_prepare", **REPO),
        tool_step("workspace_list_files", **REPO, prefix="src"),
        tool_step("workspace_read_file", **REPO, path="src/orders/pricing.py"),
        tool_step("workspace_list_files", **REPO, prefix="tests"),
    ]


def test_identifies_files_tests_and_risks_from_what_it_actually_read(rt):
    model = ScriptedModel(
        *browse(),
        final_step(
            affected_modules=[
                {
                    "name": "orders.pricing",
                    "repository_id": "repo-a",
                    "reason": "owns total()",
                    "evidence_ids": ["ev-3"],
                }
            ],
            affected_files=[
                file_claim("src/orders/pricing.py", "ev-3"),
                file_claim("src/orders/service.py", "ev-2"),
            ],
            dependencies=[
                {"name": "orders.service", "relation": "depended_on_by", "evidence_ids": ["ev-2"]}
            ],
            tests=[
                {
                    "path": "tests/test_pricing.py",
                    "status": "existing",
                    "note": "covers total()",
                    "evidence_ids": ["ev-4"],
                },
                {"status": "missing", "note": "no rounding test"},
            ],
            complexity={
                "level": "low",
                "rationale": "a single pure function",
                "evidence_ids": ["ev-3"],
            },
            risks=[
                {
                    "statement": "service.py calls total() directly",
                    "severity": "medium",
                    "evidence_ids": ["ev-2"],
                }
            ],
        ),
    )
    out = analyse(rt, model)
    assert out.status is ExecutionStatus.SUCCEEDED
    body = CodeAnalysisOutput.model_validate(out.output)
    assert body.outcome == "completed" and body.read_only is True
    assert {f.path for f in body.affected_files} == {
        "src/orders/pricing.py",
        "src/orders/service.py",
    }
    assert {e.source_type for e in body.evidence} == {"workspace"}
    assert body.tests[0].path == "tests/test_pricing.py" and body.tests[1].status == "missing"
    # language and build metadata come from the initiative profile, not the model
    assert [(r.repository_id, r.language, r.build_profile_id) for r in body.repositories] == [
        ("repo-a", "python", "build-one")
    ]
    assert "python" in model.calls[0][1] and "build-one" in model.calls[0][1]


def test_analysis_leaves_the_workspace_and_the_source_repository_untouched(rt):
    head = rt.source_head()
    model = ScriptedModel(
        *browse(),
        tool_step("workspace_apply_patch", **REPO, patch="diff --git a/x b/x\n"),
        tool_step("workspace_build", **REPO, build_profile_id="build-one"),
        tool_step("workspace_commit", **REPO, message="m", paths=["src/orders/pricing.py"]),
        final_step(affected_files=[file_claim("src/orders/pricing.py", "ev-3")]),
    )
    out = analyse(rt, model)
    assert out.status is ExecutionStatus.SUCCEEDED
    offered = model.calls[0][1].split("Available tools:")[1].split("Final output")[0]
    for tool in ("apply_patch", "build", "test", "commit", "checkout", "cleanup"):
        assert f"workspace_{tool}" not in offered
    status = rt.world.handler.invoke("workspace_status", REPO, context=rt.world.context())["data"]
    assert status["clean"] is True and rt.source_head() == head
    assert [e.operation for e in rt.world.audit.events if e.operation == "apply_patch"] == []


def test_a_file_the_model_never_saw_cannot_be_reported_as_affected(rt):
    model = ScriptedModel(
        *browse(),
        final_step(affected_files=[file_claim("src/orders/invented.py", "ev-3")]),
        final_step(affected_files=[file_claim("src/orders/pricing.py", "ev-3")]),
    )
    body = CodeAnalysisOutput.model_validate(analyse(rt, model).output)
    assert [f.path for f in body.affected_files] == ["src/orders/pricing.py"]
    assert "does not appear in the evidence" in model.calls[-1][1]


def test_a_repository_outside_the_authorized_scope_is_refused_everywhere(rt):
    model = ScriptedModel(
        tool_step("workspace_prepare", repository_id="repo-b"),
        final_step(summary="no access", affected_files=[]),
    )
    out = analyse(rt, model, input={"references": {"repositories": ["repo-b"]}})
    body = CodeAnalysisOutput.model_validate(out.output)
    assert {(s.source_id, s.status) for s in body.sources} >= {("repo-b", "denied")}
    assert all(e.outcome == "error" for e in rt.world.audit.events)  # nothing was prepared


def test_paths_and_commands_cannot_be_chosen_by_the_model_or_the_request(rt):
    model = ScriptedModel(
        tool_step("workspace_prepare", **REPO),
        tool_step("workspace_read_file", **REPO, path="../../etc/passwd"),
        tool_step("workspace_read_file", **REPO, path="/etc/passwd"),
        tool_step("workspace_list_files", **REPO, prefix=".git"),
        tool_step("workspace_read_file", repository_id="repo-a", path="x", host_path="/tmp"),
        final_step(summary="could not read anything", affected_files=[]),
    )
    out = analyse(rt, model)
    body = CodeAnalysisOutput.model_validate(out.output)
    assert body.outcome == "insufficient_evidence"
    assert not any("etc/passwd" in e.locator for e in body.evidence if e.locator)
    for bad in ({"focus_paths": ["../up"]}, {"workspace_root": "/tmp"}, {"command": "rm -rf /"}):
        refused = analyse(rt, ScriptedModel(), input=bad)
        assert refused.error.code == "invalid_request"
    assert str(rt.workspace_root()) not in json.dumps(out.output)
    assert str(rt.workspace_root()) not in "".join(call[1] for call in model.calls)


def test_a_different_initiative_language_needs_only_different_configuration(tmp_path):
    java = make_profile("initiative-java", "repo-j").model_dump(mode="json")
    java["build_profiles"][0].update(id="mvn", language="java", runtime="jdk-21")
    from ai_dlc.domain.initiative import InitiativeProfile

    profile = InitiativeProfile.model_validate(java)
    runtime = WorkspaceRuntime(tmp_path, profiles=(profile,))
    model = ScriptedModel(
        tool_step("workspace_prepare", repository_id="repo-j"),
        tool_step("workspace_list_files", repository_id="repo-j", prefix="src"),
        final_step(
            affected_files=[
                {
                    "path": "src/orders/service.py",
                    "repository_id": "repo-j",
                    "reason": "entry",
                    "evidence_ids": ["ev-2"],
                }
            ]
        ),
    )
    out = analyse(runtime, model, profile=profile, environment="production")
    body = CodeAnalysisOutput.model_validate(out.output)
    assert [(r.language, r.build_profile_id) for r in body.repositories] == [("java", "mvn")]
    assert body.lineage.environment_class == "production"
    assert "jdk-21" in model.calls[0][1]


def test_analysis_in_one_task_cannot_read_another_tasks_workspace(rt):
    first = ScriptedModel(tool_step("workspace_prepare", **REPO), final_step(affected_files=[]))
    asyncio.run(
        CodeAnalysisAgent(
            make_services(
                first, None, settings=settings_for(A.initiative.id), bind=rt.binder(first)
            )
        ).execute(invocation(objective="x"), context=rt.context(task="task-one"))
    )
    model = ScriptedModel(
        tool_step("workspace_list_files", **REPO),
        final_step(summary="nothing", affected_files=[]),
    )
    services = make_services(
        model, None, settings=settings_for(A.initiative.id), bind=rt.binder(model)
    )
    out = asyncio.run(
        CodeAnalysisAgent(services).execute(
            invocation(objective="x"), context=rt.context(task="task-two")
        )
    )
    body = CodeAnalysisOutput.model_validate(out.output)
    assert body.evidence == () and body.sources[0].status == "unavailable"


def test_sample_repository_content_is_what_the_agent_could_see(rt):
    assert set(SOURCE_FILES) <= set(
        rt.world.handler.invoke("workspace_prepare", REPO, context=rt.world.context())
        and rt.world.handler.invoke("workspace_list_files", REPO, context=rt.world.context())[
            "data"
        ]["files"]
    )
    assert copy.deepcopy(SOURCE_FILES)
