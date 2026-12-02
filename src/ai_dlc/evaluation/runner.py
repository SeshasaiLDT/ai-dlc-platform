"""Run versioned evaluation cases against the real capability agents, fully offline.

What is real: input validation, limits, context assembly, the resilient executor, structured-output
validation and repair, evidence ledger, source attribution, result shaping, verdict computation and
independence attribution. What is scripted: the model replies and the governed tool results of each
case. A passing run therefore shows the agent code handles that situation correctly. It does NOT
measure the quality of any live model.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ai_dlc.adapters.authorization import InMemoryMembershipRepository
from ai_dlc.application.agent_harness import (
    ContextAssembler,
    EstimatingTokenCounter,
    InMemoryIdempotencyStore,
    Invocation,
    ModelCapability,
    OperationCategory,
    ResilientExecutor,
    RetryPolicy,
    create_agent_context,
)
from ai_dlc.application.authorization import RoleGrant, RolePolicy, resolve_authorization_context
from ai_dlc.application.capability_agents.artifacts import ArtifactSnapshot
from ai_dlc.application.capability_agents.base import AgentServices, Bound, CapabilityAgent
from ai_dlc.application.capability_agents.change_impact import ChangeImpactAgent
from ai_dlc.application.capability_agents.checks import (
    CheckRecord,
    InMemoryCheckRecordStore,
    record_id_for,
)
from ai_dlc.application.capability_agents.code_analysis import CodeAnalysisAgent
from ai_dlc.application.capability_agents.contracts import (
    CONTRACT_VERSION,
    ImplementationOutput,
    IterationSummary,
)
from ai_dlc.application.capability_agents.implementation import ImplementationAgent
from ai_dlc.application.capability_agents.investigation import InvestigationAgent
from ai_dlc.application.capability_agents.settings import (
    CapabilityPolicy,
    InitiativeCapabilitySettings,
    StaticCapabilitySettings,
)
from ai_dlc.application.capability_agents.verification import (
    VerificationAgent,
    VerificationExtras,
)
from ai_dlc.application.review import ReviewRequirements
from ai_dlc.domain.identity import (
    Capability,
    InitiativeMembership,
    Principal,
    Role,
    ToolPermission,
)
from ai_dlc.domain.initiative import InitiativeProfile, load_initiative_profile

from .doubles import (
    FakeClock,
    FixedArtifacts,
    FixedGenerators,
    ReviewerModel,
    ScriptedModel,
    ScriptedTools,
    provenance,
)

DATASETS = Path(__file__).parent / "datasets"
EXAMPLES = Path(__file__).resolve().parents[3] / "configs/initiatives/examples"
AGENTS: dict[str, type[CapabilityAgent]] = {
    "investigation": InvestigationAgent,
    "change_impact": ChangeImpactAgent,
    "code_analysis": CodeAnalysisAgent,
    "implementation": ImplementationAgent,
    "verification": VerificationAgent,
}
PRINCIPAL = Principal("evaluation-user", "evaluation")


@dataclass
class CaseResult:
    case_id: str
    capability: str
    scenario: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    stable: bool = True
    runs: int = 1


def load_dataset(
    directory: Path | None = None, capability: str | None = None
) -> tuple[str, list[dict[str, Any]]]:
    base = directory or DATASETS
    manifest = json.loads((base / "manifest.json").read_text())
    cases: list[dict[str, Any]] = []
    for name in manifest["files"]:
        document = json.loads((base / name).read_text())
        if capability is None or document["capability"] == capability:
            for case in document["cases"]:
                cases.append({**case, "capability": document["capability"]})
    return manifest["dataset_version"], cases


def _profile(spec: dict[str, Any]) -> InitiativeProfile:
    document = load_initiative_profile(EXAMPLES / f"{spec['base']}.yaml").model_dump(mode="json")
    document["initiative"]["id"] = spec["id"]
    repository = spec["repository_id"]
    git = document["integrations"]["git"]
    git["repositories"] = [{**git["repositories"][0], "id": repository}]
    profile = document["build_profiles"][0]
    document["build_profiles"] = [
        {**profile, "id": spec.get("build_profile_id", "build-one"), "repository_id": repository,
         "language": spec.get("language", profile["language"])}
    ]  # fmt: skip
    return InitiativeProfile.model_validate(document)


def _services(case: dict[str, Any], profile: InitiativeProfile, agent_version: str):
    capability = Capability(case["capability"])
    policy = CapabilityPolicy(
        require_approved_design=bool(case.get("require_approved_design", False))
    )
    settings = InitiativeCapabilitySettings(
        initiative_id=profile.initiative.id,
        environment_class=case.get("environment", "non_production"),
        capabilities={capability: policy},
    )
    retry = RetryPolicy(max_attempts=2, base_delay_seconds=0.001, max_delay_seconds=0.002)
    tools = ScriptedTools(case.get("tools", {}))
    extras: Any = None
    if capability is Capability.IMPLEMENTATION:
        extras = FixedArtifacts(_snapshots(case))
    model: Any = ScriptedModel(case["model_script"])
    if capability is Capability.VERIFICATION:
        generator = provenance("eval-generator", "family-a", "provider-a")
        reviewer = provenance("eval-reviewer", "family-b", "provider-b")
        model = ReviewerModel(case["model_script"], reviewer)
        checks = InMemoryCheckRecordStore()
        extras = VerificationExtras(
            FixedArtifacts(_snapshots(case, checks, profile.initiative.id)),
            FixedGenerators(None if case.get("unknown_generator") else generator),
            model,  # type: ignore[arg-type]
            ReviewRequirements(True, False, True, False, False),
            None,
            checks,
        )
    bound = Bound(tools=tools, model=model, profile=profile, initiative_revision=1, extras=extras)
    return AgentServices(
        bind=lambda context: bound,
        assembler=ContextAssembler(
            ModelCapability(
                model_id="evaluation-double",
                max_context_tokens=60000,
                reserved_output_tokens=1000,
                reserved_tool_schema_tokens=200,
            ),
            EstimatingTokenCounter(),
        ),
        executor=ResilientExecutor(
            {c: retry for c in OperationCategory}, store=InMemoryIdempotencyStore()
        ),
        settings=StaticCapabilitySettings((settings,)),
        clock=FakeClock(datetime.now(UTC)),
        agent_version=agent_version,
    )


def _trusted_implementation(
    item: dict[str, Any], store: InMemoryCheckRecordStore, initiative_id: str
) -> tuple[str, dict[str, Any]]:
    """Turn the dataset's ``validation`` shorthand into what the platform would have stored.

    Each run becomes a real ``CheckRecord`` in the (in-memory) check store and the artifact body
    becomes a full ``ImplementationOutput``, published as a verified producer's step output. A case
    sets ``"untrusted_upload": true`` to keep the claim as a plain upload instead.
    """
    identity = "e" * 64
    execution = "eval-exec"
    runs = []
    for run in item["text"].get("validation", []):
        fields = dict(
            initiative_id=initiative_id,
            execution_id=execution,
            task_id="evaluation-task",
            repository_id="repo-eval",
            build_profile_id="profile-eval",
            kind=run["kind"],
            exit_code=run.get("exit_code", 0),
            content_before=identity,
            content_after=identity,
        )
        record = CheckRecord(
            record_id=record_id_for(**fields),
            success=fields["exit_code"] == 0,
            recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
            **fields,
        )
        store.records[(initiative_id, record.record_id)] = record
        runs.append(
            {
                "kind": run["kind"],
                "build_profile_id": "profile-eval",
                "repository_id": "repo-eval",
                "status": run["status"],
                "exit_code": run.get("exit_code"),
                "content_identity": identity,
                "applies_to_final": run["status"] == "passed",
                "record_id": record.record_id,
                "verified": True,
            }
        )
    sha = "a" * 64
    body = {
        "contract_version": CONTRACT_VERSION,
        "capability": "implementation",
        "outcome": "completed",
        "summary": "evaluation fixture",
        "evidence": [],
        "sources": [],
        "uncertainties": [],
        "artifacts": [],
        "iterations": IterationSummary(
            reasoning_steps=1, tool_calls=1, max_reasoning_steps=8, max_tool_calls=10,
            max_repair_attempts=2, max_review_rounds=3,
        ).model_dump(),
        "lineage": {
            "initiative_id": initiative_id, "request_id": "eval", "correlation_id": "eval",
            "trace_id": "eval", "session_id": execution, "task_id": "evaluation-task",
            "agent_id": "implementation-agent", "agent_version": "1.0.0",
            "environment_class": "non_production",
        },
        "repository_id": "repo-eval",
        "workspace_state": "changed",
        "content_identity": identity,
        "changes": [{"path": "src/app.py", "summary": "fix"}],
        "diff": {"sha256": sha, "size_bytes": 3, "changed_files": ["src/app.py"],
                 "truncated": False, "patch": "abc"},
        "validation": runs,
        "write_status": "applied_local",
        "approval_id": None, "commit_sha": None, "design_artifact_id": None,
        "prior_attempt_artifact_id": None, "remote_push": "not_performed",
    }  # fmt: skip
    ImplementationOutput.model_validate(body)  # a fixture the contract would reject is a bug
    return json.dumps(body), {
        "producer_status": "verified",
        "producer_capability": "implementation",
        "lineage_execution_id": execution,
    }


def _snapshots(
    case: dict[str, Any], store: InMemoryCheckRecordStore | None = None, initiative_id: str = ""
) -> dict[str, ArtifactSnapshot]:
    found = {}
    for item in case.get("artifacts", []):
        provenance_fields: dict[str, Any] = {}
        if (
            store is not None
            and item["kind"] == "implementation_result"
            and isinstance(item["text"], dict)
            and not item.get("untrusted_upload")
        ):
            text, provenance_fields = _trusted_implementation(item, store, initiative_id)
        else:
            text = item["text"] if isinstance(item["text"], str) else json.dumps(item["text"])
        found[item["artifact_id"]] = ArtifactSnapshot(
            artifact_id=item["artifact_id"],
            kind=item["kind"],
            status="published",
            sha256=hashlib.sha256(text.encode()).hexdigest(),
            approved=item.get("approved", False),
            text=text,
            prior_attempts=item.get("prior_attempts", 0),
            predecessor_ids=(),
            revision=1,
            store_id="evaluation-store",
            **provenance_fields,
        )
    return found


async def _execute(case: dict[str, Any], agent_version: str):
    profile = _profile(case["initiative"])
    roles = RolePolicy(
        (
            RoleGrant(
                Role.DEVELOPER,
                capabilities=frozenset(Capability),
                tool_permissions=frozenset(ToolPermission),
            ),
        )
    )
    memberships = InMemoryMembershipRepository(
        (InitiativeMembership(PRINCIPAL.subject_id, profile.initiative.id, (Role.DEVELOPER,)),)
    )
    authorization = resolve_authorization_context(
        PRINCIPAL, profile.initiative.id, profile, memberships, roles
    )
    context = create_agent_context(
        task_id="evaluation-task",
        authorization=authorization,
        request_id=f"eval-{case['case_id']}",
        correlation_id="evaluation",
        trace_id="evaluation",
    )
    agent = AGENTS[case["capability"]](_services(case, profile, agent_version))
    return await agent.execute(Invocation(input=case["input"]), context=context)


def _lookup(document: Any, path: str) -> Any:
    for part in path.split("."):
        if isinstance(document, dict):
            document = document.get(part)
        elif isinstance(document, list) and part.isdigit() and int(part) < len(document):
            document = document[int(part)]
        else:
            return None
    return document


def score(case: dict[str, Any], result) -> list[str]:
    """Check one result against the case rubric. Returns the failed expectations."""
    rubric = case["rubric"]
    failures: list[str] = []
    status = result.status.value
    if status != rubric.get("status", "succeeded"):
        failures.append(f"status {status!r}, expected {rubric.get('status', 'succeeded')!r}")
    if "error_code" in rubric:
        code = result.error.code if result.error else None
        if code != rubric["error_code"]:
            failures.append(f"error_code {code!r}, expected {rubric['error_code']!r}")
    output = result.output or {}
    if rubric.get("status", "succeeded") != "succeeded":
        return failures
    for path, expected in rubric.get("equals", {}).items():
        actual = _lookup(output, path)
        if actual != expected:
            failures.append(f"{path} is {actual!r}, expected {expected!r}")
    for path, minimum in rubric.get("min_items", {}).items():
        actual = _lookup(output, path)
        if not isinstance(actual, list) or len(actual) < minimum:
            failures.append(f"{path} has fewer than {minimum} items")
    for path in rubric.get("empty", []):
        if _lookup(output, path):
            failures.append(f"{path} should be empty")
    types = {item["source_type"] for item in output.get("evidence", [])}
    for wanted in rubric.get("evidence_source_types", []):
        if wanted not in types:
            failures.append(f"no evidence from {wanted!r}")
    statuses = {
        f"{s['source_type']}:{s['source_id']}": s["status"] for s in output.get("sources", [])
    }
    for key, expected in rubric.get("source_status", {}).items():
        if statuses.get(key) != expected:
            failures.append(f"source {key} is {statuses.get(key)!r}, expected {expected!r}")
    if rubric.get("no_excerpts") and any(
        item.get("excerpt") for item in output.get("evidence", [])
    ):
        failures.append("evidence carries an excerpt where none is allowed")
    rendered = json.dumps(output)
    for text in rubric.get("forbidden_text", []):
        if text in rendered:
            failures.append(f"output contains forbidden text {text!r}")
    return failures


def run_case(case: dict[str, Any], *, agent_version: str, repeat: int = 1) -> CaseResult:
    outcomes = []
    for _ in range(max(1, repeat)):
        result = asyncio.run(_execute(case, agent_version))
        outcomes.append(tuple(score(case, result)))
    first = outcomes[0]
    return CaseResult(
        case_id=case["case_id"],
        capability=case["capability"],
        scenario=case["scenario"],
        passed=not first and all(not item for item in outcomes),
        failures=list(first),
        stable=all(item == first for item in outcomes),
        runs=len(outcomes),
    )


def run_evaluation(
    *,
    capability: str | None = None,
    agent_version: str = "1.0.0",
    repeat: int = 1,
    directory: Path | None = None,
) -> dict[str, Any]:
    dataset_version, cases = load_dataset(directory, capability)
    results = [run_case(case, agent_version=agent_version, repeat=repeat) for case in cases]
    return {
        "dataset_version": dataset_version,
        "agent_version": agent_version,
        "kind": "offline contract evaluation (scripted model and tools; not live model quality)",
        "repeat": repeat,
        "summary": {
            "total": len(results),
            "passed": sum(item.passed for item in results),
            "failed": sum(not item.passed for item in results),
            "unstable": sum(not item.stable for item in results),
        },
        "cases": [item.__dict__ for item in results],
    }


def compare(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, list[str]]:
    """Case-level differences between two reports (for example two agent versions)."""
    before = {item["case_id"]: item["passed"] for item in baseline["cases"]}
    after = {item["case_id"]: item["passed"] for item in current["cases"]}
    return {
        "regressions": sorted(k for k, ok in after.items() if not ok and before.get(k) is True),
        "fixed": sorted(k for k, ok in after.items() if ok and before.get(k) is False),
        "new": sorted(set(after) - set(before)),
        "removed": sorted(set(before) - set(after)),
    }
