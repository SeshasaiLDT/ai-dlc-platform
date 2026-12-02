"""Immutable artifact identity, provenance and lineage (AIDLC-63). Bodies live elsewhere."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.planning.models import Identifier

ArtifactKind = Literal[
    "design",
    "implementation_result",
    "verification_report",
    "analysis",
    "code",
    "diff",
    "report",
    "citation",
    "validation_output",
    "other",
]
Relation = Literal["implements", "verifies", "derived_from", "supersedes"]
# verified: observed by the platform itself (a persisted dispatch record).
# reported: claimed by a caller or agent and stored as a claim, never as fact.
# unavailable: nobody supplied it. The registry does not guess.
ProvenanceStatus = Literal["verified", "reported", "unavailable"]
Sha256 = Field(pattern=r"^[0-9a-f]{64}$")
MAX_PREDECESSORS = 16
MAX_EVIDENCE = 64

# relation -> (kind of the new artifact, kind required of the predecessor)
LINEAGE_RULES: dict[str, tuple[str, str]] = {
    "implements": ("implementation_result", "design"),
    "verifies": ("verification_report", "implementation_result"),
}


class Producer(ContractModel):
    status: ProvenanceStatus = "unavailable"
    agent_id: str | None = Field(default=None, max_length=128)
    capability: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def honest(self):
        if (self.status == "unavailable") != (self.agent_id is None):
            raise ValueError("attribution is either absent or carries an agent ID")
        return self


class ModelProvenance(ContractModel):
    status: ProvenanceStatus = "unavailable"
    model_id: str | None = Field(default=None, max_length=128)
    provider: str | None = Field(default=None, max_length=64)
    role: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def honest(self):
        if (self.status == "unavailable") != (self.model_id is None):
            raise ValueError("model provenance is either absent or names a model")
        return self


class EvidenceRef(ContractModel):
    """A source the content cites. `reported` evidence is an unverified agent claim."""

    status: Literal["verified", "reported"] = "reported"
    source_id: str = Field(min_length=1, max_length=256)
    citation: str | None = Field(default=None, max_length=1024)


class Predecessor(ContractModel):
    artifact_id: Identifier
    relation: Relation = "derived_from"


class ExecutionLineage(ContractModel):
    execution_id: Identifier
    step_id: Identifier
    attempt: int | None = Field(default=None, ge=1)
    trace_id: str = Field(min_length=1)
    remote_task_id: str | None = None


class ArtifactRecord(ContractModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    artifact_id: Identifier
    initiative_id: Identifier
    workspace_id: Identifier
    task_id: Identifier | None = None
    kind: ArtifactKind
    title: str = Field(min_length=1, max_length=200)
    media_type: str = Field(pattern=r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$", max_length=100)
    sensitivity: Literal["standard", "restricted"] = "standard"
    # Logical artifact store from the Initiative Profile; never a bucket or prefix.
    store_id: Identifier
    sha256: str = Sha256
    size_bytes: int = Field(ge=0)
    status: Literal["pending", "published", "abandoned"] = "pending"
    producer: Producer = Producer()
    model: ModelProvenance = ModelProvenance()
    evidence: tuple[EvidenceRef, ...] = Field(default=(), max_length=MAX_EVIDENCE)
    predecessors: tuple[Predecessor, ...] = Field(default=(), max_length=MAX_PREDECESSORS)
    lineage: ExecutionLineage | None = None
    created_by: str = Field(min_length=1)
    created_provider: str = Field(min_length=1)
    created_at: datetime
    published_at: datetime | None = None
    initiative_revision: int = Field(ge=1)
    revision: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def valid(self):
        if self.created_at.tzinfo is None or (
            self.published_at is not None and self.published_at.tzinfo is None
        ):
            raise ValueError("aware timestamps required")
        if (self.status == "published") != (self.published_at is not None):
            raise ValueError("exactly published artifacts carry a publication time")
        ids = [item.artifact_id for item in self.predecessors]
        if len(set(ids)) != len(ids) or self.artifact_id in ids:
            raise ValueError("predecessors must be distinct earlier artifacts")
        for item in self.predecessors:
            rule = LINEAGE_RULES.get(item.relation)
            if rule is not None and self.kind != rule[0]:
                raise ValueError(f"only a {rule[0]} artifact {item.relation} a predecessor")
        return self


class ArtifactApproval(ContractModel):
    """Write-once approval bound to the exact content digest; the artifact is not edited."""

    artifact_id: Identifier
    initiative_id: Identifier
    sha256: str = Sha256
    approved_by: str = Field(min_length=1)
    approved_provider: str = Field(min_length=1)
    approved_at: datetime


class ArtifactEdge(ContractModel):
    artifact_id: Identifier
    predecessor_id: Identifier
    relation: Relation


class ArtifactView(ContractModel):
    artifact: ArtifactRecord
    approval: ArtifactApproval | None = None


class ArtifactLineage(ContractModel):
    """Ancestors ordered nearest first, and the direct successors."""

    artifact: ArtifactView
    ancestors: tuple[ArtifactView, ...]
    successors: tuple[ArtifactEdge, ...]
    # Related artifacts the caller may not read (or that no longer resolve): counted only.
    withheld: int = 0
    truncated: bool = False


class ArtifactBody(ContractModel):
    artifact_id: Identifier
    media_type: str
    sha256: str
    size_bytes: int
    body_base64: str
