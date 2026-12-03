"""Record a verification outcome through the existing ``IndependentReviewService``.

The service, not the agent, decides whether a review can be recorded: it re-checks the reviewer's
registry provenance, independence against the policy, evidence validity and attempt limits. Evidence
must come from a trusted source (``evidence_for``), never from model output. A rejected record is
reported as ``None`` and surfaces in the output as an uncertainty, not as an approval.
"""

from __future__ import annotations

from collections.abc import Callable

from ai_dlc.application.agent_harness import AgentContext, ArtifactReference
from ai_dlc.application.review import (
    ArtifactIdentity,
    EvidenceRecord,
    IndependentReviewService,
    ModelProvenance,
    RecordStatus,
    ReviewOutcome,
    ReviewRequirements,
    ReviewSuggestion,
    RevisionKind,
)

from .artifacts import ArtifactSnapshot
from .base import Bound
from .contracts import VerificationOutput

_OUTCOME = {
    "pass": ReviewOutcome.APPROVED,
    "fail": ReviewOutcome.CHANGES_REQUESTED,
    "inconclusive": ReviewOutcome.INCONCLUSIVE,
}


class ReviewServiceRecorder:
    def __init__(
        self,
        service: IndependentReviewService,
        evidence_for: Callable[[VerificationOutput, ArtifactSnapshot], tuple[EvidenceRecord, ...]],
        requirements: ReviewRequirements | None = None,
    ) -> None:
        self._service = service
        self._evidence_for = evidence_for
        self._requirements = requirements

    async def record(
        self,
        output: VerificationOutput,
        subject: ArtifactSnapshot,
        reviewer: ModelProvenance | None,
        generator: ModelProvenance | None,
        context: AgentContext,
        bound: Bound,
    ) -> str | None:
        if reviewer is None or bound.profile is None or bound.initiative_revision is None:
            return None
        if not output.subject or not output.subject.unchanged_during_review:
            return None  # a review of content that moved is never recorded
        identity = ArtifactIdentity(
            artifact=ArtifactReference(artifact_id=subject.artifact_id, store_id=subject.store_id),
            initiative_id=context.initiative_id,
            content_digest=subject.sha256,
            revision=subject.sha256,
            revision_kind=RevisionKind.CONTENT_ADDRESS,
            generator=generator,
        )
        codes = tuple(dict.fromkeys(f.finding_id.replace("-", "_") for f in output.findings))
        suggestion = ReviewSuggestion(
            outcome=_OUTCOME[output.verdict],
            finding_codes=codes if output.verdict == "fail" else (),
        )
        try:
            result = self._service.record_review(
                identity,
                reviewer,
                suggestion,
                self._evidence_for(output, subject),
                context=context,
                profile=bound.profile,
                initiative_revision=bound.initiative_revision,
                requirements=self._requirements,
            )
        except Exception:
            return None
        if result.status is RecordStatus.REJECTED or result.record is None:
            return None
        return result.record.review_id
