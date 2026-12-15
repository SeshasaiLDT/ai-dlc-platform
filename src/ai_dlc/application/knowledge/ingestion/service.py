"""Ingest one created object version: route, read, chunk, embed, validate, publish.

Order matters:

1. The route comes from deployment configuration and the object key. Unknown keys stop here.
2. The exact version named by the event is read, never "the latest".
3. Chunks are cut and every vector is produced and validated **before** any database write.
   Embedding is a network call and never happens inside a transaction.
4. The store replaces the object's chunks in one transaction, after deciding under a lock
   whether this version is newer than what is published.

``ingest`` never raises. Its result says what happened; the caller decides whether a
``failed`` result should be retried.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic

from pydantic import ValidationError

from ai_dlc.application.knowledge.models import ChunkMetadata

from .chunking import chunk_text
from .extraction import extract, format_for
from .models import (
    ChunkRow,
    ChunkStore,
    DocumentEmbedder,
    IngestionFailed,
    IngestionRejected,
    IngestionSettings,
    ObjectEvent,
    ObjectReader,
    Outcome,
    Publication,
    RouteTable,
    SourceIdentity,
    decide,
    is_sequencer,
)


def validate_vectors(vectors: object, *, count: int, dimensions: int) -> list[list[float]]:
    """Exactly ``count`` vectors of ``dimensions`` finite numbers, or ``IngestionFailed``."""
    if not isinstance(vectors, list) or len(vectors) != count:
        raise IngestionFailed("embedding_count_mismatch")
    checked: list[list[float]] = []
    for vector in vectors:
        if not isinstance(vector, list) or len(vector) != dimensions:
            raise IngestionFailed("embedding_dimension_mismatch")
        for value in vector:
            # bool is an int in Python; a JSON true is not a coordinate.
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise IngestionFailed("embedding_value_invalid")
            if not math.isfinite(value):
                raise IngestionFailed("embedding_value_invalid")
        checked.append([float(value) for value in vector])
    return checked


def ingestion_id_for(bucket: str, key: str, version_id: str | None, profile: str) -> str:
    """Stable for one object version and profile, so every retry and replay shares it."""
    digest = hashlib.sha256("\0".join((bucket, key, version_id or "", profile)).encode())
    return f"s3-{digest.hexdigest()[:32]}"


@dataclass(frozen=True, slots=True)
class IngestionResult:
    outcome: Outcome
    ingestion_id: str
    reason: str | None = None
    initiative_id: str | None = None
    knowledge_source_id: str | None = None
    source_class: str | None = None
    chunk_count: int = 0
    object_bytes: int | None = None
    # Stage -> milliseconds, for the stages that ran.
    timings: dict[str, int] = field(default_factory=dict)


class IngestionService:
    def __init__(
        self,
        routes: RouteTable,
        reader: ObjectReader,
        embedder: DocumentEmbedder,
        store: ChunkStore,
        settings: IngestionSettings,
        *,
        bucket: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        timer: Callable[[], float] = monotonic,
    ) -> None:
        self._routes, self._reader, self._embedder = routes, reader, embedder
        self._store, self._settings, self._bucket = store, settings, bucket
        self._clock, self._timer = clock, timer

    def ingest(self, event: ObjectEvent, *, deadline: float | None = None) -> IngestionResult:
        started = self._timer()
        facts: dict = {
            "ingestion_id": ingestion_id_for(
                event.bucket, event.key, event.version_id, self._embedder.profile
            ),
            "timings": {},
        }
        try:
            outcome, reason = self._run(event, facts, deadline), None
        except IngestionRejected as error:
            outcome, reason = "rejected", error.code
        except IngestionFailed as error:
            outcome, reason = "failed", error.code
        except Exception:  # noqa: BLE001 - a message could quote content; report the kind only
            outcome, reason = "failed", "internal_error"
        if outcome not in ("published", "duplicate"):
            facts["chunk_count"] = 0
        facts["timings"]["total_ms"] = self._elapsed(started)
        return IngestionResult(outcome=outcome, reason=reason, **facts)

    def _elapsed(self, since: float) -> int:
        return max(0, round((self._timer() - since) * 1000))

    def _run(self, event: ObjectEvent, facts: dict, deadline: float | None) -> Outcome:
        settings, timings = self._settings, facts["timings"]
        if event.bucket != self._bucket:
            raise IngestionRejected("unknown_bucket")
        if event.key.endswith("/"):
            return "skipped"  # a console "folder" placeholder, not a document
        resolved, path = self._routes.resolve(event.key)
        route = resolved.route
        facts.update(
            initiative_id=route.initiative_id,
            knowledge_source_id=route.knowledge_source_id,
            source_class=route.source_class,
        )
        if not event.version_id or event.version_id == "null":
            raise IngestionRejected("unversioned_object")
        if not event.sequencer:
            raise IngestionRejected("missing_sequencer")
        if not is_sequencer(event.sequencer):
            raise IngestionRejected("invalid_sequencer")
        is_code = route.repository is not None
        format_for(path, code=is_code)  # refuse an unsupported type before reading it
        if event.size is not None and event.size > settings.max_object_bytes:
            raise IngestionRejected("object_too_large")
        identity = SourceIdentity(
            initiative_id=route.initiative_id,
            knowledge_source_id=route.knowledge_source_id,
            embedding_profile=self._embedder.profile,
            repository=route.repository,
            document_id=None if is_code else path,
            path=path,
        )

        # Cheap early exit for replays and late events; publish() decides again under a lock.
        current = self._store.current(event.bucket, event.key, self._embedder.profile)
        try:
            early = decide(current, revision=event.version_id, sequencer=event.sequencer)
        except ValueError:
            raise IngestionRejected("invalid_sequencer") from None
        if early != "published":
            facts["chunk_count"] = current.chunk_count if early == "duplicate" else 0
            return early

        mark = self._timer()
        body = self._reader.read(
            event.bucket, event.key, event.version_id, max_bytes=settings.max_object_bytes
        )
        timings["read_ms"] = self._elapsed(mark)
        facts["object_bytes"] = len(body)

        mark = self._timer()
        extracted = extract(path, body, code=is_code)
        texts = chunk_text(
            extracted.text,
            extracted.structure,
            chunk_chars=settings.chunk_chars,
            overlap_chars=settings.chunk_overlap_chars,
        )
        timings["chunk_ms"] = self._elapsed(mark)
        if not texts:
            raise IngestionRejected("empty_document")
        if len(texts) > settings.max_chunks:
            raise IngestionRejected("too_many_chunks")

        mark = self._timer()
        vectors: list[list[float]] = []
        for start in range(0, len(texts), settings.embed_batch_size):
            vectors.extend(
                self._embedder.embed_documents(
                    texts[start : start + settings.embed_batch_size], deadline=deadline
                )
            )
        vectors = validate_vectors(vectors, count=len(texts), dimensions=self._embedder.dimensions)
        timings["embed_ms"] = self._elapsed(mark)

        ingested_at = self._clock()
        try:
            rows = tuple(
                ChunkRow(
                    metadata=ChunkMetadata(
                        initiative_id=identity.initiative_id,
                        knowledge_source_id=identity.knowledge_source_id,
                        source_class=route.source_class,
                        repository=identity.repository,
                        document_id=identity.document_id,
                        path=identity.path,
                        revision=event.version_id,
                        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
                        chunk_index=index,
                        ingestion_id=facts["ingestion_id"],
                        ingested_at=ingested_at,
                        embedding_profile=identity.embedding_profile,
                        language=extracted.language if is_code else None,
                    ),
                    text=text,
                    vector=tuple(vector),
                )
                for index, (text, vector) in enumerate(zip(texts, vectors, strict=True))
            )
        except ValidationError:
            raise IngestionRejected("metadata_invalid") from None

        mark = self._timer()
        outcome = self._store.publish(
            Publication(
                bucket=event.bucket,
                key=event.key,
                sequencer=event.sequencer,
                revision=event.version_id,
                object_sha256=hashlib.sha256(body).hexdigest(),
                ingestion_id=facts["ingestion_id"],
                ingested_at=ingested_at,
                location=resolved.location,
                identity=identity,
                rows=rows,
            )
        )
        timings["publish_ms"] = self._elapsed(mark)
        facts["chunk_count"] = len(rows)
        return outcome
