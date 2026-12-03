"""Minimal valid capability payloads shared by contract, evaluation and integration tests."""

from copy import deepcopy

from ai_dlc.application.capability_agents.contracts import CONTRACT_VERSION
from ai_dlc.domain.identity import Capability

SHA = "a" * 64


def lineage(**overrides):
    base = {
        "initiative_id": "travel-platform",
        "request_id": "req-1",
        "correlation_id": "corr-1",
        "trace_id": "trace-1",
        "session_id": "sess-1",
        "task_id": "task-1",
        "agent_id": "investigation-agent",
        "agent_version": "1.0.0",
        "environment_class": "non_production",
    }
    return {**base, **overrides}


def evidence(index=1, source_type="jira", source_id="ALPHA-1"):
    return {
        "evidence_id": f"ev-{index}",
        "source_type": source_type,
        "source_id": source_id,
        "locator": None,
        "revision": None,
        "content_sha256": SHA,
        "excerpt": "observed",
    }


ITERATIONS = {
    "reasoning_steps": 2,
    "tool_calls": 1,
    "repair_attempts": 0,
    "review_round": 0,
    "max_reasoning_steps": 8,
    "max_tool_calls": 10,
    "max_repair_attempts": 2,
    "max_review_rounds": 3,
    "exhausted": None,
}


def common(capability, **overrides):
    base = {
        "contract_version": CONTRACT_VERSION,
        "capability": capability.value,
        "outcome": "completed",
        "summary": "done",
        "partial_reason": None,
        "evidence": [evidence()],
        "sources": [
            {
                "source_type": "jira",
                "source_id": "ALPHA-1",
                "status": "consulted",
                "error_code": None,
            }
        ],
        "uncertainties": [],
        "artifacts": [],
        "iterations": deepcopy(ITERATIONS),
        "lineage": lineage(agent_id=f"{capability.value.replace('_', '-')}-agent"),
    }
    return {**base, **overrides}


def investigation_output(**overrides):
    return (
        common(
            Capability.INVESTIGATION,
            findings=[
                {
                    "finding_id": "f1",
                    "statement": "cause",
                    "confidence": "high",
                    "evidence_ids": ["ev-1"],
                }
            ],
            recommended_actions=[],
        )
        | overrides
    )


def change_impact_output(**overrides):
    from ai_dlc.application.capability_agents.contracts import DIMENSIONS

    coverage = [
        {
            "dimension": d,
            "status": "assessed" if d == "api" else "not_assessed",
            "reason": None if d == "api" else "no architecture context",
        }
        for d in DIMENSIONS
    ]
    return (
        common(
            Capability.CHANGE_IMPACT,
            impacts=[
                {
                    "dimension": "api",
                    "subject": "orders api",
                    "assessment": "contract change",
                    "severity": "medium",
                    "support": "supported",
                    "evidence_ids": ["ev-1"],
                }
            ],
            coverage=coverage,
            missing_context=["data model not provided"],
        )
        | overrides
    )


def code_analysis_output(**overrides):
    return (
        common(
            Capability.CODE_ANALYSIS,
            repositories=[
                {"repository_id": "repo-a", "language": "python", "build_profile_id": None}
            ],
            affected_modules=[],
            affected_files=[
                {
                    "path": "src/app.py",
                    "repository_id": "repo-a",
                    "reason": "entry point",
                    "evidence_ids": ["ev-1"],
                }
            ],
            dependencies=[],
            tests=[],
            complexity={"level": "low", "rationale": "small", "evidence_ids": []},
            risks=[],
            read_only=True,
        )
        | overrides
    )


def implementation_output(**overrides):
    return (
        common(
            Capability.IMPLEMENTATION,
            repository_id="repo-a",
            workspace_state="changed",
            changes=[{"path": "src/app.py", "summary": "fix"}],
            diff={
                "sha256": SHA,
                "size_bytes": 3,
                "changed_files": ["src/app.py"],
                "truncated": False,
                "patch": "abc",
            },
            validation=[],
            write_status="applied_local",
            approval_id=None,
            commit_sha=None,
            design_artifact_id=None,
            prior_attempt_artifact_id=None,
            remote_push="not_performed",
        )
        | overrides
    )


def verification_output(**overrides):
    return (
        common(
            Capability.VERIFICATION,
            verdict="pass",
            subject={
                "artifact_id": "art-1",
                "store_id": "store-1",
                "sha256": SHA,
                "unchanged_during_review": True,
            },
            criteria=[
                {"criterion_id": "c1", "result": "met", "reason": None, "evidence_ids": ["ev-1"]}
            ],
            findings=[],
            checks=[],
            reviewer={
                "deployment_id": "dep-r",
                "model_identifier": "m-r",
                "provider_id": "p-r",
                "independent": True,
                "violations": [],
            },
            review_record_id=None,
            authority="advisory",
        )
        | overrides
    )


OUTPUTS = {
    Capability.INVESTIGATION: investigation_output,
    Capability.CHANGE_IMPACT: change_impact_output,
    Capability.CODE_ANALYSIS: code_analysis_output,
    Capability.IMPLEMENTATION: implementation_output,
    Capability.VERIFICATION: verification_output,
}

INPUTS = {
    Capability.INVESTIGATION: {"objective": "why did checkout fail", "symptom": "timeouts"},
    Capability.CHANGE_IMPACT: {"objective": "assess", "change_description": "rename field"},
    Capability.CODE_ANALYSIS: {"objective": "analyse", "references": {"repositories": ["repo-a"]}},
    Capability.IMPLEMENTATION: {"objective": "implement", "repository_id": "repo-a"},
    Capability.VERIFICATION: {
        "objective": "verify",
        "subject_artifact_id": "art-1",
        "acceptance_criteria": [{"criterion_id": "c1", "statement": "works"}],
    },
}
