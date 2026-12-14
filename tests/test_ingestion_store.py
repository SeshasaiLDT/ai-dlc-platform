"""The ingestion store's SQL: what it sends, and what PostgreSQL does with it.

Two layers:

* a statement double, always run: the order of statements in the publish transaction, that
  every value is a bound parameter, rollback on failure, and credential rotation;
* real PostgreSQL with pgvector, run when ``AIDLC_TEST_POSTGRES_URL`` names a server and
  ``PGPASSWORD`` holds its superuser's password (the
  ``knowledge-store`` CI job, or locally ``docker run pgvector/pgvector:pg16``). It applies the
  checked-in SQL to a database that already holds chunks, connects as the real writer and
  reader roles, and reads the ingested chunks back through the retrieval adapter.
"""

import os
import secrets as random
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from support.ingestion import (
    BUCKET,
    CODE_PREFIX,
    DOCUMENT_PREFIX,
    SAMPLES,
    IngestionWorld,
    bag_of_words,
    version_of,
)

from ai_dlc.adapters.knowledge import PgVectorChunkStore, PgVectorSearch, ingestion_store
from ai_dlc.adapters.secrets import InMemorySecretStore
from ai_dlc.application.knowledge.ingestion import (
    ChunkLocation,
    ChunkRow,
    IngestionFailed,
    Publication,
    SourceIdentity,
)
from ai_dlc.application.knowledge.models import ChunkMetadata
from ai_dlc.application.knowledge.service import PhysicalQuery
from ai_dlc.application.resource_bindings.models import KnowledgeIsolation
from ai_dlc.application.secrets import ConnectionSecret, ConnectionSecrets, CredentialRejected
from ai_dlc.deployment.ingestion import IngestionIncomplete, writer_credential

ROOT = Path(__file__).resolve().parents[1]
PROFILE = "cohere-embed-v4-1024"
DOCUMENT = (SAMPLES / "architecture/booking-confirmation.md").read_text()
CODE = (SAMPLES / "codebase/confirmation_codes.py").read_text()
DOCUMENT_KEY = DOCUMENT_PREFIX + "booking-confirmation.md"
CODE_KEY = CODE_PREFIX + "src/travel_api/confirmation_codes.py"
HOSTILE = "x'); DROP TABLE knowledge.chunks; --"


def publication(*, revision="v2", sequencer="0B", texts=("alpha", HOSTILE), **changes):
    identity = SourceIdentity("travel-platform", "architecture", PROFILE, None, HOSTILE, "a/b.md")
    rows = tuple(
        ChunkRow(
            metadata=ChunkMetadata(
                initiative_id=identity.initiative_id,
                knowledge_source_id=identity.knowledge_source_id,
                source_class="design_document",
                document_id=identity.document_id,
                path=identity.path,
                revision=revision,
                content_sha256="a" * 64,
                chunk_index=index,
                ingestion_id="s3-test",
                ingested_at=datetime(2026, 12, 14, tzinfo=UTC),
                embedding_profile=PROFILE,
            ),
            text=text,
            vector=(0.25, -1.0),
        )
        for index, text in enumerate(texts)
    )
    values = dict(
        bucket=BUCKET, key="travel-platform/architecture/a/b.md", sequencer=sequencer,
        revision=revision, object_sha256="b" * 64, ingestion_id="s3-test",
        ingested_at=datetime(2026, 12, 14, tzinfo=UTC),
        location=ChunkLocation("chunks", "knowledge"), identity=identity, rows=rows,
    )  # fmt: skip
    values.update(changes)
    return Publication(**values)


class Recorder:
    """A DB-API connection that records statements and answers the state query."""

    def __init__(self, state_row=None, fail_on: str | None = None) -> None:
        self.statements: list[tuple[str, tuple]] = []
        self.state_row, self.fail_on = state_row, fail_on
        self.events: list[str] = []

    def cursor(self):
        return self

    def execute(self, sql, parameters=()):
        self.statements.append((sql, tuple(parameters)))
        if self.fail_on and sql.startswith(self.fail_on):
            raise RuntimeError('duplicate key: Key (content)=(canary-row-content) host "10.0.3.7"')

    def fetchone(self):
        return self.state_row

    def commit(self):
        self.events.append("commit")

    def rollback(self):
        self.events.append("rollback")

    def close(self):
        self.events.append("close")


def secret(version="v1"):
    return ConnectionSecret({"username": "aidlc_ingest_writer", "password": "canary-pw"}, version)


def store_over(connection):
    return PgVectorChunkStore(lambda refresh: secret(), lambda _secret: connection)


# -- statements ----------------------------------------------------------------------------------


def test_a_publish_is_one_transaction_lock_decide_replace_record_commit():
    connection = Recorder()
    assert store_over(connection).publish(publication()) == "published"
    expected = [
        "SET LOCAL statement_timeout = 30000",
        "SET LOCAL lock_timeout = 15000",
        "SELECT pg_advisory_xact_lock(CAST(%s AS bigint))",
        'SELECT "revision", "sequencer", "ingestion_id"',
        'DELETE FROM "knowledge"."chunks" WHERE',
        'INSERT INTO "knowledge"."chunks" (',
        'INSERT INTO "knowledge"."ingested_objects" (',
    ]
    assert len(connection.statements) == len(expected)
    for (sql, _), prefix in zip(connection.statements, expected, strict=True):
        assert sql.startswith(prefix), sql
    assert connection.statements[3][0].endswith("FOR UPDATE")
    assert connection.events == ["commit", "close"]
    delete_sql, delete_values = connection.statements[4]
    assert '"initiative_id" = %s' in delete_sql and '"embedding_profile" = %s' in delete_sql
    assert delete_values == ("travel-platform", "architecture", PROFILE, None, HOSTILE, "a/b.md")


def test_every_value_is_a_bound_parameter_and_vectors_are_cast_not_spliced():
    connection = Recorder()
    store_over(connection).publish(publication())
    text = "\n".join(sql for sql, _ in connection.statements)
    assert HOSTILE not in text and "DROP" not in text and "alpha" not in text
    assert "0.25" not in text and "travel-platform" not in text
    insert_sql, values = connection.statements[5]
    assert insert_sql.count("%s::vector") == 2 and insert_sql.count("%s") == 2 * 15
    assert HOSTILE in values and "[0.25,-1.0]" in values


@pytest.mark.parametrize("relation", ['chunks"; DROP TABLE x; --', "a.b.c", "knowledge.", ""])
def test_a_relation_that_is_not_a_plain_name_never_reaches_a_statement(relation):
    with pytest.raises(ValueError):
        ingestion_store.delete_statement(relation, publication().identity)
    with pytest.raises(ValueError):
        ChunkLocation(relation)


def state_row(revision, sequencer, relation="knowledge.chunks", path="a/b.md"):
    return (revision, sequencer, "s3-old", 4, relation, "travel-platform", "architecture",
            None, HOSTILE, path)  # fmt: skip


def test_a_replay_or_an_older_event_writes_nothing():
    for row, expected in (
        (state_row("v2", "0B"), "duplicate"),
        (state_row("v9", "0C"), "superseded"),
    ):
        connection = Recorder(state_row=row)
        assert store_over(connection).publish(publication()) == expected
        assert not any(sql.startswith(("DELETE", "INSERT")) for sql, _ in connection.statements)
        assert connection.events == ["rollback", "close"]


def test_a_newer_revision_also_clears_chunks_left_under_a_previous_route():
    connection = Recorder(state_row=state_row("v1", "0A", "legacy.chunks", "old/path.md"))
    assert store_over(connection).publish(publication()) == "published"
    deletes = [(sql, values) for sql, values in connection.statements if sql.startswith("DELETE")]
    assert [sql.split(" WHERE")[0] for sql, _ in deletes] == [
        'DELETE FROM "legacy"."chunks"',
        'DELETE FROM "knowledge"."chunks"',
    ]
    assert deletes[0][1][-1] == "old/path.md"


def test_a_failure_inside_the_transaction_rolls_back_and_keeps_driver_text_out():
    connection = Recorder(fail_on='INSERT INTO "knowledge"."chunks"')
    with pytest.raises(IngestionFailed) as error:
        store_over(connection).publish(publication())
    assert error.value.code == "store_write_failed"
    assert connection.events == ["rollback", "close"]  # never committed
    assert error.value.__cause__ is None and "canary" not in repr(error.value)

    def refuse(_secret):
        raise RuntimeError("could not connect to db.internal.test:5432")

    with pytest.raises(IngestionFailed) as down:
        PgVectorChunkStore(lambda refresh: secret(), refuse).current(BUCKET, "k", PROFILE)
    assert down.value.code == "store_unavailable" and "db.internal" not in repr(down.value)


def test_a_rejected_credential_is_re_read_once_and_only_a_new_version_is_tried():
    secrets = InMemorySecretStore({"writer": {"username": "w", "password": "old"}})
    logins: list[str] = []

    def connect(credential):
        logins.append(credential.reveal("password"))
        if credential.reveal("password") != "new":
            raise CredentialRejected
        return Recorder()

    store = PgVectorChunkStore(writer_credential(secrets, "writer"), connect)
    with pytest.raises(IngestionFailed) as unchanged:
        store.publish(publication())
    assert unchanged.value.code == "store_credential_rejected" and logins == ["old"]
    secrets.rotate("writer", {"username": "w", "password": "new"})
    assert store.publish(publication()) == "published"
    assert logins == ["old", "old", "new"] and secrets.reads == ["writer"] * 3
    assert store.publish(publication()) == "published" and len(secrets.reads) == 3  # cached


# -- real PostgreSQL + pgvector ------------------------------------------------------------------

URL = os.environ.get("AIDLC_TEST_POSTGRES_URL")
postgres = pytest.mark.skipif(not URL, reason="AIDLC_TEST_POSTGRES_URL is not set")
READER_SECRET = "aidlc/dev/connections/knowledge/shared-vector"
WRITER_SECRET = "aidlc/dev/ingestion/knowledge-writer/shared-vector"


def sql_statements(name: str) -> list[str]:
    """The same split scripts/deploy/platform.sh applies."""
    statements = []
    for statement in (ROOT / "infrastructure/database" / name).read_text().split("\n--;\n"):
        lines = [line for line in statement.splitlines() if not line.startswith("--")]
        if "".join(lines).strip():
            statements.append("\n".join(lines).strip())
    return statements


def plain_connect(credential):
    """Like ``pg8000_connect`` without TLS: the local test server has no certificate."""
    import pg8000.dbapi

    try:
        connection = pg8000.dbapi.connect(
            user=credential.reveal("username"),
            password=credential.reveal("password"),
            host=credential.reveal("host"),
            port=int(credential.reveal("port")),
            database=credential.reveal("dbname"),
            timeout=10,
        )
    except pg8000.dbapi.DatabaseError as error:
        detail = error.args[0] if error.args and isinstance(error.args[0], dict) else {}
        if detail.get("C") in {"28P01", "28000"}:
            raise CredentialRejected from None
        raise
    connection.autocommit = False
    return connection


class Database:
    def __init__(self) -> None:
        import pg8000.dbapi

        # The URL carries no credential: the password comes from PGPASSWORD.
        parts = urlsplit(URL)
        self.name = f"ingest_{random.token_hex(6)}"
        self._admin = dict(
            user=parts.username or os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD"),
            host=parts.hostname,
            port=parts.port or 5432,
        )
        server = pg8000.dbapi.connect(database=parts.path.lstrip("/") or "postgres", **self._admin)
        server.autocommit = True
        server.cursor().execute(f'CREATE DATABASE "{self.name}"')
        server.close()
        self.admin = pg8000.dbapi.connect(database=self.name, **self._admin)
        self.admin.autocommit = True
        self.passwords = {
            "aidlc_reader": random.token_hex(12),
            "aidlc_ingest_writer": random.token_hex(12),
        }
        self.secrets = InMemorySecretStore()

    def run(self, sql: str, parameters=()):
        cursor = self.admin.cursor()
        cursor.execute(sql, parameters)
        return [list(row) for row in cursor.fetchall()] if cursor.description else []

    def store_credentials(self) -> None:
        for (role, password), name in zip(
            self.passwords.items(), (READER_SECRET, WRITER_SECRET), strict=True
        ):
            self.run(f"ALTER ROLE {role} PASSWORD '{password}'")
            self.secrets.rotate(
                name,
                {"username": role, "password": password, "host": self._admin["host"],
                 "port": self._admin["port"], "dbname": self.name},
            )  # fmt: skip

    def login(self, role: str):
        return plain_connect(
            ConnectionSecret(
                {"username": role, "password": self.passwords[role], "host": self._admin["host"],
                 "port": str(self._admin["port"]), "dbname": self.name},
                "v1",
            )
        )  # fmt: skip

    def chunks(self, where: str = "TRUE"):
        return self.run(
            "SELECT path, chunk_index, revision, content, knowledge_source_id "
            f"FROM knowledge.chunks WHERE {where} ORDER BY path, chunk_index"
        )


TABLE_FACTS = (
    "SELECT c.oid, c.relfilenode, (SELECT count(*) FROM pg_indexes WHERE schemaname = 'knowledge' "
    "AND tablename = 'chunks') FROM pg_class c WHERE c.oid = 'knowledge.chunks'::regclass"
)
LEGACY = (
    "INSERT INTO knowledge.chunks (initiative_id, knowledge_source_id, source_class, document_id, "
    "revision, content_sha256, chunk_index, ingestion_id, ingested_at, embedding_profile, content, "
    "embedding) VALUES ('travel-platform', 'architecture', 'design_document', 'loaded-by-hand', "
    "'v1', %s, 0, 'manual-1', now(), 'titan-v2-1024', 'a chunk that predates ingestion', "
    "%s::vector)"
)


@pytest.fixture(scope="module")
def database():
    db = Database()
    # The schema as dev has it today, already holding a chunk.
    for statement in sql_statements("knowledge.sql"):
        db.run(statement)
    db.run(LEGACY, ("c" * 64, "[" + ",".join(["0.5"] * 1024) + "]"))
    db.before = db.run(TABLE_FACTS)
    for _ in range(2):  # safe to run again
        for statement in sql_statements("knowledge-ingestion.sql"):
            db.run(statement)
        for statement in sql_statements("knowledge.sql"):
            db.run(statement)
    db.store_credentials()
    yield db
    db.admin.close()


@pytest.fixture
def world(database):
    database.run("DELETE FROM knowledge.chunks WHERE ingestion_id <> 'manual-1'")
    database.run("DELETE FROM knowledge.ingested_objects")
    return IngestionWorld(
        secret_store=database.secrets,
        connect=plain_connect,
        chunk_chars=400,
        chunk_overlap_chars=40,
    )


@postgres
def test_the_migration_is_additive_on_a_schema_that_already_holds_chunks(database):
    after = database.run(TABLE_FACTS)
    assert after == database.before  # same table, same storage, same indexes: not rebuilt
    assert database.chunks("ingestion_id = 'manual-1'")[0][3] == "a chunk that predates ingestion"
    assert database.run("SELECT count(*) FROM knowledge.ingested_objects") is not None


@postgres
def test_handler_to_postgres_writes_every_contract_column(world, database):
    document = world.upload(DOCUMENT_KEY, DOCUMENT)
    code = world.upload(CODE_KEY, CODE)
    assert [line["outcome"] for line in world.log] == ["published", "published"]
    columns = tuple(ChunkMetadata.model_fields)
    rows = database.run(
        f"SELECT {', '.join(columns)}, content, vector_dims(embedding) FROM knowledge.chunks "
        "WHERE ingestion_id <> 'manual-1' ORDER BY knowledge_source_id, chunk_index"
    )
    assert len(rows) == world.log[0]["chunk_count"] + world.log[1]["chunk_count"] >= 4
    for row in rows:
        item = ChunkMetadata(**dict(zip(columns, row[: len(columns)], strict=True)))
        assert item.initiative_id == "travel-platform" and item.embedding_profile == PROFILE
        assert item.ingested_at.utcoffset() is not None and row[-1] == 1024
        if item.knowledge_source_id == "architecture":
            assert (item.source_class, item.document_id, item.repository, item.language) == (
                "design_document", "booking-confirmation.md", None, None,
            )  # fmt: skip
            assert item.revision == version_of(document)
        else:
            assert (item.source_class, item.repository, item.document_id, item.language) == (
                "code", "travel-api", None, "python",
            )  # fmt: skip
            assert item.path == "src/travel_api/confirmation_codes.py"
            assert item.revision == version_of(code)
    states = database.run(
        "SELECT object_key, revision, chunk_count, chunk_relation FROM knowledge.ingested_objects "
        "ORDER BY object_key"
    )
    assert [state[0] for state in states] == [DOCUMENT_KEY, CODE_KEY]
    assert states[0][1:] == [version_of(document), world.log[0]["chunk_count"], "knowledge.chunks"]
    assert len(database.chunks("ingestion_id = 'manual-1'")) == 1  # untouched


@postgres
def test_replays_newer_and_older_events_in_postgres(world, database):
    older = world.s3.put(DOCUMENT_KEY, "# Old\n\nolder revision\n")
    first = world.s3.put(DOCUMENT_KEY, DOCUMENT)
    world.deliver(first)
    published = database.chunks("path = 'booking-confirmation.md'")
    assert len(published) >= 3
    for _ in range(2):
        assert world.deliver(first)["outcomes"] == {"duplicate": 1}
    assert world.deliver(older)["outcomes"] == {"superseded": 1}
    assert database.chunks("path = 'booking-confirmation.md'") == published
    newer = world.upload(DOCUMENT_KEY, "# New\n\nonly this remains\n")
    assert database.chunks("path = 'booking-confirmation.md'") == [
        [
            "booking-confirmation.md",
            0,
            version_of(newer),
            "# New\n\nonly this remains",
            "architecture",
        ]
    ]
    assert world.deliver(first)["outcomes"] == {"superseded": 1}


@postgres
def test_concurrent_deliveries_leave_exactly_one_set_in_postgres(world, database):
    record = world.s3.put(DOCUMENT_KEY, DOCUMENT)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: world.deliver(record), range(8)))
    outcomes = sorted(next(iter(result["outcomes"])) for result in results)
    assert outcomes == ["duplicate"] * 7 + ["published"]
    rows = database.chunks("path = 'booking-confirmation.md'")
    assert [row[1] for row in rows] == list(range(len(rows))) and len(rows) >= 3
    assert database.run("SELECT count(*) FROM knowledge.ingested_objects") == [[1]]


@postgres
def test_a_failure_mid_transaction_keeps_the_published_revision_in_postgres(
    world, database, monkeypatch
):
    world.upload(DOCUMENT_KEY, DOCUMENT)
    published = database.chunks("path = 'booking-confirmation.md'")
    state = database.run("SELECT revision, sequencer FROM knowledge.ingested_objects")
    real = ingestion_store.insert_statements

    def broken(publication):  # the delete and the first insert succeed, then the write fails
        return [
            *real(publication),
            ('INSERT INTO "knowledge"."chunks" ("content") VALUES (%s)', ("x",)),
        ]

    monkeypatch.setattr(ingestion_store, "insert_statements", broken)
    record = world.s3.put(DOCUMENT_KEY, "# Next\n\nnot yet published\n")
    with pytest.raises(IngestionIncomplete):
        world.deliver(record)
    assert world.log[-1]["reason"] == "store_write_failed"
    assert database.chunks("path = 'booking-confirmation.md'") == published
    assert database.run("SELECT revision, sequencer FROM knowledge.ingested_objects") == state
    monkeypatch.undo()
    assert world.deliver(record)["outcomes"] == {"published": 1}
    assert [row[3] for row in database.chunks("path = 'booking-confirmation.md'")] == [
        "# Next\n\nnot yet published"
    ]


@postgres
def test_the_writer_can_only_replace_chunks_and_the_reader_stays_read_only(world, database):
    import pg8000.dbapi

    world.upload(DOCUMENT_KEY, DOCUMENT)

    def refused(role: str, sql: str) -> bool:
        connection = database.login(role)
        try:
            connection.cursor().execute(sql)
            connection.rollback()
            return False
        except pg8000.dbapi.DatabaseError as error:
            connection.rollback()
            # 42501 insufficient_privilege, 25006 read_only_sql_transaction
            return error.args[0]["C"] in {"42501", "25006"}
        finally:
            connection.close()

    for sql in (
        "UPDATE knowledge.chunks SET content = 'tampered'",
        "TRUNCATE knowledge.chunks",
        "DROP TABLE knowledge.chunks",
        "ALTER TABLE knowledge.chunks ADD COLUMN extra text",
        "CREATE TABLE knowledge.other (id int)",
        "CREATE TABLE public.other (id int)",
        "DELETE FROM knowledge.ingested_objects",
    ):
        assert refused("aidlc_ingest_writer", sql), sql
    for sql in (
        "DELETE FROM knowledge.chunks",
        "INSERT INTO knowledge.ingested_objects (bucket) VALUES ('x')",
        "SELECT * FROM knowledge.ingested_objects",
        "UPDATE knowledge.chunks SET content = 'tampered'",
    ):
        assert refused("aidlc_reader", sql), sql
    assert not refused("aidlc_reader", "SELECT count(*) FROM knowledge.chunks")


class QueryEmbedder:
    """Stands in for the query side (``search_query``) in the same embedding space."""

    profile = PROFILE

    def embed(self, text: str) -> list[float]:
        return bag_of_words(text)


@postgres
def test_ingested_chunks_are_retrieved_through_the_platform_s_pgvector_adapter(world, database):
    document = world.upload(DOCUMENT_KEY, DOCUMENT)
    world.upload(CODE_KEY, CODE)
    search = PgVectorSearch(
        ConnectionSecrets(database.secrets, environment="dev"), QueryEmbedder(), plain_connect
    )

    def query(source: str, text: str, **filters):
        return search.search(
            PhysicalQuery(
                connection_alias="shared-vector",
                table="chunks",
                namespace="knowledge",
                isolation=KnowledgeIsolation.FILTERED_SHARED_LOCATION,
                required_filters=(
                    ("initiative_id", "travel-platform"),
                    ("knowledge_source_id", source),
                ),
                caller_filters=tuple(filters.items()),
                query=text,
                top_k=3,
            )
        )

    hits = query("architecture", "How long is an unpaid booking held before it is released?")
    assert "held for 17 minutes" in hits[0].text and hits[0].score > hits[-1].score
    assert hits[0].metadata.document_id == "booking-confirmation.md"
    assert hits[0].metadata.revision == version_of(document)
    assert all(hit.metadata.knowledge_source_id == "architecture" for hit in hits)
    # The row loaded under another embedding profile is never compared with these vectors.
    assert all(hit.metadata.embedding_profile == PROFILE for hit in hits)
    code = query("codebase", "new confirmation code alphabet", path_prefix="src/travel_api/")
    assert code[0].metadata.repository == "travel-api" and "CODE_LENGTH = 8" in code[0].text
    assert query("codebase", "confirmation", path_prefix="docs/") == []
