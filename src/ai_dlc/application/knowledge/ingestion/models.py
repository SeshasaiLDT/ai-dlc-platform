"""Ingestion contracts: trusted routes in, complete chunk publications out.

Nothing here names AWS, S3 or PostgreSQL. A *route* is deployment configuration: it maps an
intake prefix to the initiative, logical knowledge source, source class and repository that
every object under that prefix belongs to. An object's bytes and its user-controlled metadata
are data only; they never choose or widen a route.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from re import fullmatch
from typing import Literal, Protocol

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.knowledge.models import ChunkMetadata, SourceClass
from ai_dlc.application.planning.models import Identifier

Outcome = Literal["published", "duplicate", "superseded", "skipped", "rejected", "failed"]
_SEQUENCER = r"[0-9A-Fa-f]{1,128}"
_SQL_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,62}"


class IngestionRejected(Exception):
    """The input can never be ingested as it is. Retrying the same event cannot help."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class IngestionFailed(Exception):
    """A dependency failed. The same event may succeed later, and replaying it is safe."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _contained_path(value: str) -> bool:
    return (
        bool(value)
        and not value.startswith("/")
        and "\\" not in value
        and value.isprintable()
        and all(part not in ("", ".", "..") for part in value.split("/"))
    )


class IngestionRoute(ContractModel):
    """Everything under ``prefix`` in the intake bucket belongs to one logical source."""

    prefix: str = Field(min_length=2, max_length=512)
    initiative_id: Identifier
    knowledge_source_id: Identifier
    source_class: SourceClass
    # Set for code routes only: the repository the uploaded files are attributed to.
    repository: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def valid(self):
        if not self.prefix.endswith("/") or not _contained_path(self.prefix[:-1]):
            raise ValueError("a route prefix is a relative path that ends with '/'")
        if (self.source_class == "code") != (self.repository is not None):
            raise ValueError("code routes name a repository; document routes do not")
        return self


class IngestionSettings(ContractModel):
    """Bounds on one ingestion. Sizes are characters, so chunking needs no tokenizer."""

    chunk_chars: int = Field(default=2000, ge=200, le=8000)
    chunk_overlap_chars: int = Field(default=200, ge=0, le=2000)
    max_object_bytes: int = Field(default=1_048_576, ge=1, le=20_971_520)
    max_chunks: int = Field(default=500, ge=1, le=5000)
    embed_batch_size: int = Field(default=48, ge=1, le=96)

    @model_validator(mode="after")
    def valid(self):
        if self.chunk_overlap_chars * 2 > self.chunk_chars:
            raise ValueError("overlap must be at most half of the chunk size")
        return self


@dataclass(frozen=True, slots=True)
class ChunkLocation:
    """Where a logical source's chunks are stored: taken from its Resource Binding."""

    table: str
    namespace: str | None = None

    def __post_init__(self) -> None:
        for name in (self.table, self.namespace):
            if name is not None and fullmatch(_SQL_NAME, name) is None:
                raise ValueError("invalid chunk location")

    @property
    def relation(self) -> str:
        return self.table if self.namespace is None else f"{self.namespace}.{self.table}"


@dataclass(frozen=True, slots=True)
class ResolvedRoute:
    route: IngestionRoute
    location: ChunkLocation


class RouteTable:
    """Prefix -> route. Prefixes never overlap, so a key resolves to at most one route."""

    def __init__(self, routes: Iterable[ResolvedRoute]) -> None:
        self._routes = tuple(sorted(routes, key=lambda item: item.route.prefix))
        if not self._routes:
            raise ValueError("at least one ingestion route is required")
        prefixes = [item.route.prefix for item in self._routes]
        for index, prefix in enumerate(prefixes):
            if any(other.startswith(prefix) for other in prefixes[index + 1 :]):
                raise ValueError("ingestion route prefixes must not overlap")

    def __iter__(self):
        return iter(self._routes)

    def resolve(self, key: str) -> tuple[ResolvedRoute, str]:
        """The route for an object key and the key's path below the route's prefix."""
        for item in self._routes:
            if key.startswith(item.route.prefix):
                path = key[len(item.route.prefix) :]
                if not _contained_path(path):
                    raise IngestionRejected("invalid_object_path")
                return item, path
        raise IngestionRejected("unknown_route")


@dataclass(frozen=True, slots=True)
class ObjectEvent:
    """One created object version, as the event source reported it."""

    bucket: str
    key: str
    version_id: str | None
    sequencer: str | None
    size: int | None = None


def is_sequencer(value: object) -> bool:
    return isinstance(value, str) and fullmatch(_SEQUENCER, value) is not None


def sequencer_is_newer(candidate: str, current: str) -> bool:
    """Order two S3 sequencers **of the same object key**.

    S3 defines the order as: right-pad the shorter value with zeros, then compare the
    hexadecimal strings lexicographically. Sequencers of different keys are not comparable,
    so callers only ever pass two values recorded for one key.
    """
    if not (is_sequencer(candidate) and is_sequencer(current)):
        raise ValueError("invalid sequencer")
    width = max(len(candidate), len(current))
    return candidate.upper().ljust(width, "0") > current.upper().ljust(width, "0")


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    """What retrieval sees as one source: all chunks of it are replaced together."""

    initiative_id: str
    knowledge_source_id: str
    embedding_profile: str
    repository: str | None
    document_id: str | None
    path: str


@dataclass(frozen=True, slots=True)
class PublishedState:
    """The revision currently published for one object and embedding profile."""

    revision: str
    sequencer: str
    ingestion_id: str
    chunk_count: int
    relation: str
    identity: SourceIdentity


@dataclass(frozen=True, slots=True)
class ChunkRow:
    metadata: ChunkMetadata
    text: str
    vector: tuple[float, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Publication:
    """A complete, validated set of chunks for one object version. Published atomically."""

    bucket: str
    key: str
    sequencer: str
    revision: str
    object_sha256: str
    ingestion_id: str
    ingested_at: datetime
    location: ChunkLocation
    identity: SourceIdentity
    rows: tuple[ChunkRow, ...] = field(repr=False)


def decide(current: PublishedState | None, *, revision: str, sequencer: str) -> Outcome:
    """Whether an object version may replace what is published. The single ordering rule."""
    if current is None:
        return "published"
    if current.revision == revision:
        return "duplicate"
    return "published" if sequencer_is_newer(sequencer, current.sequencer) else "superseded"


class ObjectReader(Protocol):
    def read(self, bucket: str, key: str, version_id: str, *, max_bytes: int) -> bytes:
        """Exactly that version's bytes, or ``IngestionRejected`` / ``IngestionFailed``."""


class DocumentEmbedder(Protocol):
    profile: str
    dimensions: int

    def embed_documents(
        self, texts: list[str], *, deadline: float | None = None
    ) -> list[list[float]]:
        """One validated vector per text, in order, or ``IngestionFailed``."""


class ChunkStore(Protocol):
    def current(self, bucket: str, key: str, embedding_profile: str) -> PublishedState | None:
        """What is published for the object now. A hint; ``publish`` decides under a lock."""

    def publish(self, publication: Publication) -> Outcome:
        """Replace the object's chunks in one transaction, or change nothing."""
