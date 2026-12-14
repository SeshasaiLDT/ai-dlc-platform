"""Atomic publication of an object's chunks to PostgreSQL + pgvector.

One transaction per object version:

1. take a transaction-scoped advisory lock on the object and profile, then lock its row in
   ``knowledge.ingested_objects`` (the row may not exist yet; the advisory lock covers that);
2. decide, against the locked row, whether this version is new, a replay or older;
3. delete the rows the object's *previous* publication wrote, insert the complete new set,
   and record the version in ``ingested_objects``;
4. commit. Any error rolls everything back, so the previously published revision stays
   exactly as it was and readers never see a partial set.

Ownership is exact. The lock and the state row are per bucket, key and profile, so the delete
is too: it removes only rows carrying the ``ingestion_id`` recorded for this object's previous
publication, in the relation and scope recorded with it. A first publication deletes nothing.
Rows written by another object that maps to the same logical source and path, and rows that
were in the table before ingestion existed, are never touched.

Concurrent deliveries of the same object wait at step 1; the second one then finds its own
revision already recorded and changes nothing. Every value is a bound parameter. Relation
names come from validated Resource Bindings and are checked again before quoting.

The writer's credential is a ``ConnectionSecret`` read at the moment of connecting. A rejected
credential triggers one re-read (rotation), not a retry loop. No error text from the driver is
kept: it can quote a host, a role or row content.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from re import fullmatch
from threading import Lock

from ai_dlc.application.knowledge.ingestion import (
    IngestionFailed,
    Outcome,
    Publication,
    PublishedState,
    SourceIdentity,
    decide,
)
from ai_dlc.application.knowledge.models import ChunkMetadata
from ai_dlc.application.secrets import ConnectionSecret, CredentialRejected

_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]{0,62}"
_COLUMNS = tuple(ChunkMetadata.model_fields)
STATE_RELATION = "knowledge.ingested_objects"
_STATE_COLUMNS = (
    "revision", "sequencer", "ingestion_id", "chunk_count", "chunk_relation",
    "initiative_id", "knowledge_source_id", "repository", "document_id", "path",
)  # fmt: skip
#: Rows per INSERT statement: bounded statements, far below the driver's parameter limit.
INSERT_BATCH = 50


def _relation(name: str) -> str:
    parts = name.split(".")
    if not 1 <= len(parts) <= 2 or any(fullmatch(_IDENTIFIER, part) is None for part in parts):
        raise ValueError("invalid SQL identifier")
    return ".".join(f'"{part}"' for part in parts)


def _vector(values: tuple[float, ...]) -> str:
    return "[" + ",".join(repr(float(value)) for value in values) + "]"


def lock_key(bucket: str, key: str, profile: str) -> int:
    """A signed 64-bit advisory-lock key. A collision only makes two objects take turns."""
    digest = hashlib.sha256("\0".join((bucket, key, profile)).encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


_STATE_SELECT = (
    f"SELECT {', '.join(f'"{name}"' for name in _STATE_COLUMNS)} FROM {_relation(STATE_RELATION)} "
    'WHERE "bucket" = %s AND "object_key" = %s AND "embedding_profile" = %s'
)
_STATE_UPSERT = (
    f"INSERT INTO {_relation(STATE_RELATION)} "
    '("bucket", "object_key", "embedding_profile", "sequencer", "revision", "object_sha256", '
    '"ingestion_id", "chunk_count", "chunk_relation", "initiative_id", "knowledge_source_id", '
    '"repository", "document_id", "path", "published_at") '
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    'ON CONFLICT ("bucket", "object_key", "embedding_profile") DO UPDATE SET '
    '"sequencer" = EXCLUDED."sequencer", "revision" = EXCLUDED."revision", '
    '"object_sha256" = EXCLUDED."object_sha256", "ingestion_id" = EXCLUDED."ingestion_id", '
    '"chunk_count" = EXCLUDED."chunk_count", "chunk_relation" = EXCLUDED."chunk_relation", '
    '"initiative_id" = EXCLUDED."initiative_id", '
    '"knowledge_source_id" = EXCLUDED."knowledge_source_id", '
    '"repository" = EXCLUDED."repository", "document_id" = EXCLUDED."document_id", '
    '"path" = EXCLUDED."path", "published_at" = EXCLUDED."published_at"'
)


def delete_statement(previous: PublishedState) -> tuple[str, tuple]:
    """The rows one recorded publication wrote, and no others.

    ``ingestion_id`` is unique to an object version and profile. The scope columns repeat what
    the state row recorded, so the statement can only ever reach the source it published to.
    """
    identity = previous.identity
    sql = (
        f"DELETE FROM {_relation(previous.relation)} WHERE "
        '"ingestion_id" = %s AND "initiative_id" = %s AND "knowledge_source_id" = %s '
        'AND "embedding_profile" = %s'
    )
    return sql, (
        previous.ingestion_id,
        identity.initiative_id,
        identity.knowledge_source_id,
        identity.embedding_profile,
    )


def insert_statements(publication: Publication) -> list[tuple[str, tuple]]:
    columns = ", ".join(f'"{name}"' for name in (*_COLUMNS, "content", "embedding"))
    row = "(" + ", ".join(["%s"] * (len(_COLUMNS) + 1)) + ", %s::vector)"
    statements = []
    for start in range(0, len(publication.rows), INSERT_BATCH):
        batch = publication.rows[start : start + INSERT_BATCH]
        values: list[object] = []
        for item in batch:
            values.extend(getattr(item.metadata, name) for name in _COLUMNS)
            values.extend((item.text, _vector(item.vector)))
        statements.append(
            (
                f"INSERT INTO {_relation(publication.location.relation)} ({columns}) "
                f"VALUES {', '.join([row] * len(batch))}",
                tuple(values),
            )
        )
    return statements


def _state(row) -> PublishedState | None:
    if row is None:
        return None
    values = dict(zip(_STATE_COLUMNS, row, strict=True))
    return PublishedState(
        revision=values["revision"],
        sequencer=values["sequencer"],
        ingestion_id=values["ingestion_id"],
        chunk_count=int(values["chunk_count"]),
        relation=values["chunk_relation"],
        identity=SourceIdentity(
            initiative_id=values["initiative_id"],
            knowledge_source_id=values["knowledge_source_id"],
            embedding_profile="",  # filled by the caller: it is part of the row's key
            repository=values["repository"],
            document_id=values["document_id"],
            path=values["path"],
        ),
    )


class PgVectorChunkStore:
    def __init__(
        self,
        credential: Callable[[bool], ConnectionSecret],
        connect: Callable[[ConnectionSecret], object],
        *,
        statement_timeout_ms: int = 30_000,
        lock_timeout_ms: int = 15_000,
    ) -> None:
        self._credential, self._connect = credential, connect
        self._statement_timeout, self._lock_timeout = (
            int(statement_timeout_ms),
            int(lock_timeout_ms),
        )

    def current(self, bucket: str, key: str, embedding_profile: str) -> PublishedState | None:
        def read(connection) -> PublishedState | None:
            cursor = connection.cursor()
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(f"SET LOCAL statement_timeout = {self._statement_timeout}")
            cursor.execute(_STATE_SELECT, (bucket, key, embedding_profile))
            state = _with_profile(_state(cursor.fetchone()), embedding_profile)
            connection.rollback()
            return state

        return self._session(read)

    def publish(self, publication: Publication) -> Outcome:
        if not publication.rows:
            raise ValueError("a publication has at least one chunk")
        profile = publication.identity.embedding_profile
        # Built before connecting: an invalid relation name never opens a transaction.
        inserts = insert_statements(publication)

        def write(connection) -> Outcome:
            cursor = connection.cursor()
            cursor.execute(f"SET LOCAL statement_timeout = {self._statement_timeout}")
            cursor.execute(f"SET LOCAL lock_timeout = {self._lock_timeout}")
            cursor.execute(
                "SELECT pg_advisory_xact_lock(CAST(%s AS bigint))",
                (lock_key(publication.bucket, publication.key, profile),),
            )
            cursor.execute(
                _STATE_SELECT + " FOR UPDATE", (publication.bucket, publication.key, profile)
            )
            current = _with_profile(_state(cursor.fetchone()), profile)
            outcome = decide(
                current, revision=publication.revision, sequencer=publication.sequencer
            )
            if outcome != "published":
                connection.rollback()
                return outcome
            # Only what this object's previous publication wrote, where it wrote it: after a
            # route change that is the old source or table. Nothing on a first publication.
            if current is not None:
                cursor.execute(*delete_statement(current))
            for statement in inserts:
                cursor.execute(*statement)
            identity = publication.identity
            cursor.execute(
                _STATE_UPSERT,
                (
                    publication.bucket, publication.key, profile, publication.sequencer.upper(),
                    publication.revision, publication.object_sha256, publication.ingestion_id,
                    len(publication.rows), publication.location.relation,
                    identity.initiative_id, identity.knowledge_source_id, identity.repository,
                    identity.document_id, identity.path, publication.ingested_at,
                ),
            )  # fmt: skip
            connection.commit()
            return outcome

        return self._session(write)

    def _session(self, use):
        secret = self._credential(False)
        try:
            return self._attempt(secret, use)
        except CredentialRejected:
            fresh = self._credential(True)
            if fresh.version_id == secret.version_id:
                raise IngestionFailed("store_credential_rejected") from None
        try:
            return self._attempt(fresh, use)
        except CredentialRejected:
            raise IngestionFailed("store_credential_rejected") from None

    def _attempt(self, secret: ConnectionSecret, use):
        try:
            connection = self._connect(secret)
        except CredentialRejected:
            raise
        except Exception:  # noqa: BLE001 - driver errors can name the host and port
            raise IngestionFailed("store_unavailable") from None
        try:
            return use(connection)
        except (IngestionFailed, ValueError):
            _quietly(connection.rollback)
            raise
        except Exception:  # noqa: BLE001 - driver errors can quote row content
            _quietly(connection.rollback)
            raise IngestionFailed("store_write_failed") from None
        finally:
            _quietly(connection.close)


def _with_profile(state: PublishedState | None, profile: str) -> PublishedState | None:
    if state is None:
        return None
    identity = state.identity
    return PublishedState(
        revision=state.revision,
        sequencer=state.sequencer,
        ingestion_id=state.ingestion_id,
        chunk_count=state.chunk_count,
        relation=state.relation,
        identity=SourceIdentity(
            identity.initiative_id, identity.knowledge_source_id, profile,
            identity.repository, identity.document_id, identity.path,
        ),
    )  # fmt: skip


def _quietly(action) -> None:
    try:
        action()
    except Exception:  # noqa: BLE001, S110 - cleanup after a failure must not mask it
        pass


class InMemoryChunkStore:
    """The same publication rules without a database, for tests and local runs.

    ``fail_next_publish`` makes the next publish fail after its writes were staged, which is
    how a test shows that a failed ingest leaves the published revision untouched.
    """

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.states: dict[tuple[str, str, str], PublishedState] = {}
        self.fail_next_publish = False
        self._lock = Lock()

    def current(self, bucket: str, key: str, embedding_profile: str) -> PublishedState | None:
        return self.states.get((bucket, key, embedding_profile))

    def publish(self, publication: Publication) -> Outcome:
        identity = publication.identity
        object_key = (publication.bucket, publication.key, identity.embedding_profile)
        with self._lock:
            current = self.states.get(object_key)
            outcome = decide(
                current, revision=publication.revision, sequencer=publication.sequencer
            )
            if outcome != "published":
                return outcome
            staged = [
                row
                for row in self.rows
                if current is None
                or (row["relation"], row["ingestion_id"])
                != (current.relation, current.ingestion_id)
            ]
            staged.extend(
                {
                    "relation": publication.location.relation,
                    "identity": identity,
                    "content": item.text,
                    "embedding": item.vector,
                    **item.metadata.model_dump(),
                }
                for item in publication.rows
            )
            if self.fail_next_publish:
                self.fail_next_publish = False
                raise IngestionFailed("store_write_failed")
            self.rows = staged
            self.states[object_key] = PublishedState(
                revision=publication.revision,
                sequencer=publication.sequencer.upper(),
                ingestion_id=publication.ingestion_id,
                chunk_count=len(publication.rows),
                relation=publication.location.relation,
                identity=identity,
            )
            return outcome
