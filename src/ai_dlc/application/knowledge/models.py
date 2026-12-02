"""Logical knowledge retrieval contracts (AIDLC-101). No physical names appear here."""

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.planning.models import Identifier

SourceClass = Literal[
    "code", "functional_concept", "design_document", "release_note", "runbook", "other"
]
# The only metadata fields a caller may filter on. `initiative_id` and
# `knowledge_source_id` are never caller-controlled: the service sets them.
CALLER_FILTER_FIELDS = frozenset(
    {"source_class", "repository", "document_id", "path_prefix", "language", "revision"}
)
RESERVED_FILTER_FIELDS = frozenset({"initiative_id", "knowledge_source_id"})
Text = Field(min_length=1, max_length=512)


class ChunkMetadata(ContractModel):
    """Required on every stored chunk, in every topology."""

    initiative_id: Identifier
    knowledge_source_id: Identifier
    source_class: SourceClass
    # Identity of what the chunk came from: exactly one of repository or document.
    repository: str | None = Field(default=None, min_length=1, max_length=256)
    document_id: str | None = Field(default=None, min_length=1, max_length=256)
    path: str | None = Field(default=None, min_length=1, max_length=1024)
    # Provenance: which immutable revision of the source, and which ingestion wrote it.
    revision: str = Text  # commit SHA, document version, release tag
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    chunk_index: int = Field(ge=0)
    ingestion_id: str = Text
    ingested_at: datetime
    # The embedding space. Vectors from different profiles are never compared.
    embedding_profile: str = Text
    language: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def valid(self):
        if (self.repository is None) == (self.document_id is None):
            raise ValueError("exactly one of repository or document_id identifies the source")
        if self.source_class == "code" and self.repository is None:
            raise ValueError("code chunks come from a repository")
        if self.ingested_at.tzinfo is None:
            raise ValueError("aware timestamp required")
        return self


class RetrievalRequest(ContractModel):
    initiative_id: Identifier
    # Logical knowledge source IDs from the Initiative Profile.
    sources: tuple[Identifier, ...] = Field(min_length=1, max_length=8)
    query: str = Field(min_length=1, max_length=4000)
    top_k: int = Field(default=8, ge=1, le=50)
    filters: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid(self):
        if len(set(self.sources)) != len(self.sources):
            raise ValueError("duplicate knowledge source")
        for name, value in self.filters.items():
            if name not in CALLER_FILTER_FIELDS:
                raise ValueError("unsupported filter")
            if not value or len(value) > 256:
                raise ValueError("invalid filter value")
        return self


class Hit(ContractModel):
    """What a vector search adapter returns for one chunk."""

    text: str = Field(max_length=32_000)
    score: float
    metadata: ChunkMetadata


class RetrievedChunk(ContractModel):
    knowledge_source_id: Identifier
    text: str
    score: float
    metadata: ChunkMetadata


class RetrievalResult(ContractModel):
    chunks: tuple[RetrievedChunk, ...]
