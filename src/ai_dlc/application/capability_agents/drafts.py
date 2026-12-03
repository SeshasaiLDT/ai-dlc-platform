"""What a model is allowed to author. Everything else in an output is runtime-owned.

A draft carries no evidence ledger, source statuses, iteration counts, lineage, identity or
outcome. The runtime fills those from what it observed, so a model cannot invent a citation,
claim a source it never read, or set its own status.
"""

from __future__ import annotations

from pydantic import Field

from ai_dlc.application.agent_harness.models import ContractModel

from .contracts import (
    AffectedFile,
    AffectedModule,
    ChangedFile,
    ChangeImpactOutput,
    CodeAnalysisOutput,
    CodeRisk,
    Complexity,
    CriterionResult,
    DependencyNote,
    DimensionCoverage,
    Finding,
    ImpactItem,
    ImplementationOutput,
    InvestigationOutput,
    NextAction,
    ShortText,
    TestCoverageNote,
    Text,
    Uncertainty,
    VerificationFinding,
    VerificationOutput,
)


class Draft(ContractModel):
    summary: Text
    uncertainties: tuple[Uncertainty, ...] = Field(default=(), max_length=50)

    def has_substance(self) -> bool:
        """Whether the draft contains the capability's primary content."""
        raise NotImplementedError


class InvestigationDraft(Draft):
    findings: tuple[Finding, ...] = Field(default=(), max_length=50)
    recommended_actions: tuple[NextAction, ...] = Field(default=(), max_length=20)

    def has_substance(self) -> bool:
        return bool(self.findings)


class ChangeImpactDraft(Draft):
    impacts: tuple[ImpactItem, ...] = Field(default=(), max_length=100)
    coverage: tuple[DimensionCoverage, ...] = Field(default=(), max_length=8)
    missing_context: tuple[ShortText, ...] = Field(default=(), max_length=30)

    def has_substance(self) -> bool:
        return any(item.status == "assessed" for item in self.coverage)


class CodeAnalysisDraft(Draft):
    affected_modules: tuple[AffectedModule, ...] = Field(default=(), max_length=100)
    affected_files: tuple[AffectedFile, ...] = Field(default=(), max_length=200)
    dependencies: tuple[DependencyNote, ...] = Field(default=(), max_length=100)
    tests: tuple[TestCoverageNote, ...] = Field(default=(), max_length=100)
    complexity: Complexity | None = None
    risks: tuple[CodeRisk, ...] = Field(default=(), max_length=50)

    def has_substance(self) -> bool:
        return bool(self.affected_files or self.affected_modules)


class ImplementationDraft(Draft):
    # The model describes the files it changed; the runtime verifies them against the real diff.
    changes: tuple[ChangedFile, ...] = Field(default=(), max_length=100)

    def has_substance(self) -> bool:
        return bool(self.changes)


class VerificationDraft(Draft):
    criteria: tuple[CriterionResult, ...] = Field(default=(), max_length=50)
    findings: tuple[VerificationFinding, ...] = Field(default=(), max_length=100)

    def has_substance(self) -> bool:
        return bool(self.criteria)


DRAFT_FOR = {
    InvestigationOutput: InvestigationDraft,
    ImplementationOutput: ImplementationDraft,
    ChangeImpactOutput: ChangeImpactDraft,
    CodeAnalysisOutput: CodeAnalysisDraft,
    VerificationOutput: VerificationDraft,
}
