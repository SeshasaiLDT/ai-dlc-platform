"""Versioned behavioral contract shared by the five reusable SDLC capability agents (AIDLC-67).

These models are the *payload* inside the existing harness envelopes. Requests arrive as
``Invocation.input`` and results leave as ``ExecutionResult.output``; status, errors, request /
correlation / trace identifiers and A2A transport stay exactly as the harness defines them.

Nothing here carries identity, permissions, endpoints, credentials, physical resource names or
filesystem paths. Logical identifiers only; the trusted platform resolves them. Output lineage
is filled by the runtime from the trusted ``AgentContext``, never from model text.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StringConstraints, field_validator, model_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.agent_harness.structured_output import ArtifactReference
from ai_dlc.application.local_workspace.models import valid_relative_path
from ai_dlc.domain.identity import Capability

CONTRACT_VERSION = "1.0.0"
_MAJOR = CONTRACT_VERSION.split(".")[0]

LogicalId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
EvidenceId = Annotated[str, StringConstraints(pattern=r"^ev-[0-9]{1,4}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=2000)]
ShortText = Annotated[str, StringConstraints(min_length=1, max_length=300)]

Confidence = Literal["low", "medium", "high"]
Severity = Literal["info", "low", "medium", "high", "critical"]
SourceType = Literal["jira", "servicenow", "knowledge", "repository", "workspace", "artifact"]
EnvironmentClass = Literal["production", "non_production"]
Outcome = Literal["completed", "partial", "insufficient_evidence"]
LimitKind = Literal[
    "reasoning_steps",
    "tool_calls",
    "repair_attempts",
    "review_rounds",
    "repeated_call",
    "deadline",
    "cancelled",
]

# Stable error codes for ``ExecutionError.code``. The harness error envelope is unchanged.
ERROR_CODES = frozenset(
    {
        "invalid_request",  # input failed the capability schema
        "unsupported_contract_version",
        "limit_override_rejected",  # a request tried to loosen trusted limits
        "configuration_missing",  # no trusted settings for the initiative
        "model_unavailable",
        "model_output_invalid",  # malformed after the bounded repair attempts
        "iteration_limit_exhausted",  # exhausted with no useful partial evidence
        "deadline_exceeded",
        "cancelled",
        "approval_required",
        "authorization_failed",
        "workspace_failed",
        "subject_modified",  # verification subject changed while it was being reviewed
        "independence_unverifiable",  # no reviewer satisfies the independence policy
    }
)


class RequestedLimits(ContractModel):
    """A request may only tighten the trusted limits. Larger values are rejected, not clamped."""

    max_reasoning_steps: int | None = Field(default=None, ge=1, le=100)
    max_tool_calls: int | None = Field(default=None, ge=0, le=200)
    max_repair_attempts: int | None = Field(default=None, ge=0, le=10)


class References(ContractModel):
    """Logical resource identifiers. Tools and bindings decide whether each is reachable."""

    jira_issues: tuple[LogicalId, ...] = Field(default=(), max_length=20)
    servicenow_records: tuple[LogicalId, ...] = Field(default=(), max_length=20)
    knowledge_sources: tuple[LogicalId, ...] = Field(default=(), max_length=8)
    repositories: tuple[LogicalId, ...] = Field(default=(), max_length=10)
    artifacts: tuple[LogicalId, ...] = Field(default=(), max_length=10)

    @model_validator(mode="after")
    def distinct(self) -> References:
        for name in type(self).model_fields:
            values = getattr(self, name)
            if len(set(values)) != len(values):
                raise ValueError(f"{name} must be distinct")
        return self


class CapabilityInput(ContractModel):
    contract_version: str = CONTRACT_VERSION
    objective: str = Field(min_length=1, max_length=4000)
    references: References = References()
    limits: RequestedLimits = RequestedLimits()

    @field_validator("contract_version")
    @classmethod
    def compatible(cls, value: str) -> str:
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value) or value.split(".")[0] != _MAJOR:
            raise ValueError("unsupported contract major version")
        return value

    @field_validator("objective")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("objective must be nonblank")
        return value


# --- common output building blocks ---------------------------------------------------------


class Evidence(ContractModel):
    """One observation made by the runtime through a governed tool. Models cite, never create."""

    evidence_id: EvidenceId
    source_type: SourceType
    source_id: LogicalId
    locator: str | None = Field(default=None, max_length=512)
    revision: str | None = Field(default=None, max_length=128)
    content_sha256: Sha256
    excerpt: str | None = Field(default=None, max_length=400)


class SourceStatus(ContractModel):
    """Honest account of each source the agent tried, including the ones it could not use."""

    source_type: SourceType
    source_id: LogicalId
    status: Literal["consulted", "empty", "denied", "unavailable", "not_configured", "skipped"]
    error_code: str | None = Field(default=None, max_length=64)


class Uncertainty(ContractModel):
    statement: Text
    reason: Literal[
        "missing_context", "source_unavailable", "source_denied", "conflicting", "insufficient"
    ]
    evidence_ids: tuple[EvidenceId, ...] = ()


class NextAction(ContractModel):
    action: Text
    rationale: Text
    priority: Literal["low", "medium", "high"] = "medium"
    evidence_ids: tuple[EvidenceId, ...] = ()


class IterationSummary(ContractModel):
    """What the bounded loop actually spent (AIDLC-74), reported on every result."""

    reasoning_steps: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    repair_attempts: int = Field(default=0, ge=0)
    review_round: int = Field(default=0, ge=0)
    max_reasoning_steps: int = Field(default=0, ge=0)
    max_tool_calls: int = Field(default=0, ge=0)
    max_repair_attempts: int = Field(default=0, ge=0)
    max_review_rounds: int = Field(default=0, ge=0)
    exhausted: LimitKind | None = None


class Lineage(ContractModel):
    """Copied from the trusted execution context by the runtime."""

    initiative_id: str
    request_id: str
    correlation_id: str
    trace_id: str
    session_id: str
    task_id: str | None = None
    agent_id: str
    agent_version: str
    environment_class: EnvironmentClass


class CapabilityOutput(ContractModel):
    contract_version: Literal["1.0.0"] = "1.0.0"
    capability: Capability
    outcome: Outcome
    summary: Text
    partial_reason: str | None = Field(default=None, max_length=300)
    evidence: tuple[Evidence, ...] = Field(default=(), max_length=200)
    sources: tuple[SourceStatus, ...] = Field(default=(), max_length=100)
    uncertainties: tuple[Uncertainty, ...] = Field(default=(), max_length=50)
    artifacts: tuple[ArtifactReference, ...] = Field(default=(), max_length=20)
    iterations: IterationSummary
    lineage: Lineage

    @model_validator(mode="after")
    def coherent(self) -> CapabilityOutput:
        if (self.outcome == "partial") != (self.partial_reason is not None):
            raise ValueError("partial_reason is required exactly when the outcome is partial")
        known = {item.evidence_id for item in self.evidence}
        if len(known) != len(self.evidence):
            raise ValueError("evidence identifiers must be unique")
        for group in self._cited():
            if not set(group) <= known:
                raise ValueError("every cited evidence ID must exist in the evidence ledger")
        return self

    def _cited(self) -> list[tuple[str, ...]]:
        """Every evidence-ID tuple any payload field cites (tuple or single nested object)."""
        groups: list[tuple[str, ...]] = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            for item in value if isinstance(value, tuple) else (value,):
                cited = getattr(item, "evidence_ids", None)
                if isinstance(cited, tuple):
                    groups.append(cited)
        return groups


# --- Investigation ------------------------------------------------------------------------


class Finding(ContractModel):
    finding_id: LogicalId
    statement: Text
    confidence: Confidence
    evidence_ids: tuple[EvidenceId, ...] = Field(min_length=1)


class InvestigationInput(CapabilityInput):
    """Environment (production / non-production) is trusted configuration, not a request field."""

    symptom: str | None = Field(default=None, max_length=4000)


class InvestigationOutput(CapabilityOutput):
    capability: Literal[Capability.INVESTIGATION] = Capability.INVESTIGATION  # type: ignore[assignment]
    findings: tuple[Finding, ...] = Field(default=(), max_length=50)
    recommended_actions: tuple[NextAction, ...] = Field(default=(), max_length=20)

    @model_validator(mode="after")
    def findings_distinct(self) -> InvestigationOutput:
        ids = [item.finding_id for item in self.findings]
        if len(set(ids)) != len(ids):
            raise ValueError("finding identifiers must be unique")
        if self.outcome == "completed" and not self.findings:
            raise ValueError("a completed investigation reports at least one finding")
        return self


# --- Change Impact ------------------------------------------------------------------------

ImpactDimension = Literal[
    "business_process",
    "application",
    "api",
    "data",
    "upstream",
    "downstream",
    "operational",
    "documentation",
]
DIMENSIONS: tuple[str, ...] = (
    "business_process",
    "application",
    "api",
    "data",
    "upstream",
    "downstream",
    "operational",
    "documentation",
)


class ImpactItem(ContractModel):
    dimension: ImpactDimension
    subject: ShortText
    assessment: Text
    severity: Severity
    # supported: backed by cited evidence. inferred: reasoned from evidence. unknown: no basis.
    support: Literal["supported", "inferred", "unknown"]
    evidence_ids: tuple[EvidenceId, ...] = ()

    @model_validator(mode="after")
    def evidence_matches_support(self) -> ImpactItem:
        if self.support != "unknown" and not self.evidence_ids:
            raise ValueError("supported or inferred impacts must cite evidence")
        return self


class DimensionCoverage(ContractModel):
    dimension: ImpactDimension
    status: Literal["assessed", "not_assessed"]
    reason: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def reason_when_missing(self) -> DimensionCoverage:
        if self.status == "not_assessed" and not self.reason:
            raise ValueError("a dimension that was not assessed must say why")
        return self


class ChangeImpactInput(CapabilityInput):
    change_description: str = Field(min_length=1, max_length=4000)
    investigation: InvestigationOutput | None = None


class ChangeImpactOutput(CapabilityOutput):
    capability: Literal[Capability.CHANGE_IMPACT] = Capability.CHANGE_IMPACT  # type: ignore[assignment]
    impacts: tuple[ImpactItem, ...] = Field(default=(), max_length=100)
    coverage: tuple[DimensionCoverage, ...] = Field(default=(), max_length=len(DIMENSIONS))
    missing_context: tuple[ShortText, ...] = Field(default=(), max_length=30)

    @model_validator(mode="after")
    def covers_every_dimension_once(self) -> ChangeImpactOutput:
        if sorted(item.dimension for item in self.coverage) != sorted(DIMENSIONS):
            raise ValueError("coverage must state every impact dimension exactly once")
        assessed = {item.dimension for item in self.coverage if item.status == "assessed"}
        if any(item.dimension not in assessed for item in self.impacts):
            raise ValueError("impacts may only be reported for assessed dimensions")
        return self


# --- Code Analysis ------------------------------------------------------------------------


def _relative(value: str) -> str:
    if not valid_relative_path(value):
        raise ValueError("a safe repository-relative path is required")
    return value


RepoPath = Annotated[
    str, StringConstraints(min_length=1, max_length=512), AfterValidator(_relative)
]


class RepositoryProfile(ContractModel):
    repository_id: LogicalId
    language: str | None = Field(default=None, max_length=64)
    build_profile_id: LogicalId | None = None


class AffectedFile(ContractModel):
    path: RepoPath
    repository_id: LogicalId
    reason: Text
    evidence_ids: tuple[EvidenceId, ...] = Field(min_length=1)


class AffectedModule(ContractModel):
    name: ShortText
    repository_id: LogicalId
    reason: Text
    evidence_ids: tuple[EvidenceId, ...] = Field(min_length=1)


class DependencyNote(ContractModel):
    name: ShortText
    relation: Literal["depends_on", "depended_on_by", "external"]
    evidence_ids: tuple[EvidenceId, ...] = Field(min_length=1)


class TestCoverageNote(ContractModel):
    path: RepoPath | None = None
    status: Literal["existing", "missing", "suggested"]
    note: Text
    evidence_ids: tuple[EvidenceId, ...] = ()

    @model_validator(mode="after")
    def existing_is_cited(self) -> TestCoverageNote:
        if self.status == "existing" and (self.path is None or not self.evidence_ids):
            raise ValueError("an existing test needs a path and cited evidence")
        return self


class Complexity(ContractModel):
    level: Literal["low", "medium", "high", "unknown"]
    rationale: Text
    evidence_ids: tuple[EvidenceId, ...] = ()


class CodeRisk(ContractModel):
    statement: Text
    severity: Severity
    evidence_ids: tuple[EvidenceId, ...] = Field(min_length=1)


class CodeAnalysisInput(CapabilityInput):
    # Repository-relative path prefixes to look at first. Validated; never a host path.
    focus_paths: tuple[RepoPath, ...] = Field(default=(), max_length=10)
    change_impact: ChangeImpactOutput | None = None


class CodeAnalysisOutput(CapabilityOutput):
    capability: Literal[Capability.CODE_ANALYSIS] = Capability.CODE_ANALYSIS  # type: ignore[assignment]
    repositories: tuple[RepositoryProfile, ...] = Field(default=(), max_length=10)
    affected_modules: tuple[AffectedModule, ...] = Field(default=(), max_length=100)
    affected_files: tuple[AffectedFile, ...] = Field(default=(), max_length=200)
    dependencies: tuple[DependencyNote, ...] = Field(default=(), max_length=100)
    tests: tuple[TestCoverageNote, ...] = Field(default=(), max_length=100)
    complexity: Complexity | None = None
    risks: tuple[CodeRisk, ...] = Field(default=(), max_length=50)
    read_only: Literal[True] = True


# --- Implementation -----------------------------------------------------------------------


class ChangedFile(ContractModel):
    path: RepoPath
    summary: ShortText


class DiffEvidence(ContractModel):
    """The platform's own view of the change, read back from the task workspace."""

    sha256: Sha256
    size_bytes: int = Field(ge=0)
    changed_files: tuple[RepoPath, ...] = Field(max_length=100)
    truncated: bool
    patch: str = Field(max_length=32768)


class ValidationRun(ContractModel):
    """One build or test the platform ran, and exactly which content it evaluated.

    ``content_identity`` is the workspace state after the command (HEAD, staged and unstaged
    changes, untracked files). A run only validates the final result when ``applies_to_final`` is
    true: same repository and profile, command left the content unchanged, and that content is
    still the final content. Earlier runs stay as history with ``applies_to_final`` false.
    ``record_id`` names the trusted check record; without one the run is ``verified: false`` and no
    reviewer may rely on it.
    """

    kind: Literal["build", "test"]
    build_profile_id: LogicalId
    repository_id: LogicalId | None = None
    status: Literal["passed", "failed", "not_run"]
    exit_code: int | None = None
    summary: str = Field(default="", max_length=500)
    content_identity: Sha256 | None = None
    mutated_content: bool = False
    applies_to_final: bool = False
    record_id: str | None = Field(default=None, max_length=128)
    verified: bool = False

    @model_validator(mode="after")
    def status_matches_exit(self) -> ValidationRun:
        if self.status == "passed" and self.exit_code not in (None, 0):
            raise ValueError("a passed run cannot have a nonzero exit code")
        if self.status == "failed" and self.exit_code == 0:
            raise ValueError("a failed run cannot have a zero exit code")
        if self.applies_to_final and not (self.verified and self.content_identity):
            raise ValueError("only a verified run with a content identity can apply to the result")
        return self


class ImplementationInput(CapabilityInput):
    repository_id: LogicalId
    # An approved design (or analysis) artifact the change must follow, when policy requires one.
    design_artifact_id: LogicalId | None = None
    # The previous implementation attempt, when this is a revision after verification feedback.
    prior_attempt_artifact_id: LogicalId | None = None
    build_profile_id: LogicalId | None = None
    code_analysis: CodeAnalysisOutput | None = None
    commit: bool = False  # request only; policy and approval still decide


class ImplementationOutput(CapabilityOutput):
    capability: Literal[Capability.IMPLEMENTATION] = Capability.IMPLEMENTATION  # type: ignore[assignment]
    repository_id: LogicalId
    workspace_state: Literal["changed", "unchanged", "not_prepared", "unverified"]
    # Identity of the final reviewable content, read back from the workspace by the runtime.
    content_identity: Sha256 | None = None
    changes: tuple[ChangedFile, ...] = Field(default=(), max_length=100)
    diff: DiffEvidence | None = None
    validation: tuple[ValidationRun, ...] = Field(default=(), max_length=10)
    write_status: Literal["applied_local", "approval_required", "denied", "not_attempted"]
    approval_id: str | None = Field(default=None, max_length=128)
    commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
    design_artifact_id: LogicalId | None = None
    prior_attempt_artifact_id: LogicalId | None = None
    remote_push: Literal["not_performed"] = "not_performed"


# --- Verification -------------------------------------------------------------------------


class Criterion(ContractModel):
    criterion_id: LogicalId
    statement: Text


class CriterionResult(ContractModel):
    criterion_id: LogicalId
    result: Literal["met", "not_met", "not_evaluable"]
    reason: str | None = Field(default=None, max_length=500)
    evidence_ids: tuple[EvidenceId, ...] = ()

    @model_validator(mode="after")
    def met_is_evidenced(self) -> CriterionResult:
        if self.result == "met" and not self.evidence_ids:
            raise ValueError("a criterion cannot be met without cited evidence")
        if self.result != "met" and not self.reason:
            raise ValueError("an unmet or unevaluable criterion must say why")
        return self


class VerificationFinding(ContractModel):
    finding_id: LogicalId
    category: Literal["acceptance", "security", "architecture", "regression", "test", "quality"]
    severity: Severity
    statement: Text
    evidence_ids: tuple[EvidenceId, ...] = Field(min_length=1)


class CheckRun(ContractModel):
    """A check the platform actually ran or could not run. Never a model claim."""

    kind: Literal["build", "test", "policy", "static_analysis"]
    status: Literal["passed", "failed", "not_run"]
    detail: str = Field(default="", max_length=300)
    evidence_ids: tuple[EvidenceId, ...] = ()


class SubjectRef(ContractModel):
    artifact_id: LogicalId
    store_id: LogicalId
    sha256: Sha256
    unchanged_during_review: bool


class ReviewerAttribution(ContractModel):
    deployment_id: str
    model_identifier: str
    provider_id: str
    independent: bool
    violations: tuple[str, ...] = ()


class VerificationInput(CapabilityInput):
    subject_artifact_id: LogicalId
    acceptance_criteria: tuple[Criterion, ...] = Field(min_length=1, max_length=50)
    security_rules: tuple[ShortText, ...] = Field(default=(), max_length=30)
    architecture_rules: tuple[ShortText, ...] = Field(default=(), max_length=30)
    implementation: ImplementationOutput | None = None

    @model_validator(mode="after")
    def distinct_criteria(self) -> VerificationInput:
        ids = [item.criterion_id for item in self.acceptance_criteria]
        if len(set(ids)) != len(ids):
            raise ValueError("criterion identifiers must be unique")
        return self


class VerificationOutput(CapabilityOutput):
    capability: Literal[Capability.VERIFICATION] = Capability.VERIFICATION  # type: ignore[assignment]
    verdict: Literal["pass", "fail", "inconclusive"]
    subject: SubjectRef | None = None
    criteria: tuple[CriterionResult, ...] = Field(default=(), max_length=50)
    findings: tuple[VerificationFinding, ...] = Field(default=(), max_length=100)
    checks: tuple[CheckRun, ...] = Field(default=(), max_length=20)
    reviewer: ReviewerAttribution | None = None
    review_record_id: str | None = Field(default=None, max_length=128)
    # A verification verdict is advice. Approval is a separate human/platform decision.
    authority: Literal["advisory"] = "advisory"

    @model_validator(mode="after")
    def verdict_is_earned(self) -> VerificationOutput:
        if self.verdict == "pass":
            blocking = [f for f in self.findings if f.severity in ("high", "critical")]
            if (
                not self.criteria
                or any(item.result != "met" for item in self.criteria)
                or blocking
                or any(item.status != "passed" for item in self.checks)
                or self.subject is None
                or not self.subject.unchanged_during_review
                or self.reviewer is None
                or not self.reviewer.independent
                or self.outcome != "completed"
            ):
                raise ValueError("pass requires every criterion met by an independent reviewer")
        return self
