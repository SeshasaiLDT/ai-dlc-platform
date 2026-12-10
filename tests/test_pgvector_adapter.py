"""The pgvector adapter's statement and isolation properties (AIDLC-84, AIDLC-88).

The database is a double that applies the filters found in the adapter's own SQL (see
``support/deployment.py``), so these tests show what the statement asks for. They do not run
PostgreSQL: index behaviour, recall and timing are staging checks.
"""

import logging

import pytest
from support.deployment import INITIATIVE, FakePostgres, StagingWorld

from ai_dlc.adapters.knowledge import build_statement
from ai_dlc.application.knowledge import KnowledgeError, RetrievalRequest
from ai_dlc.application.knowledge.service import PhysicalQuery
from ai_dlc.application.resource_bindings.models import KnowledgeIsolation
from ai_dlc.domain.identity import Principal

OTHER = "field-operations"
DANA = Principal("dana", "oidc")


def physical(**changes):
    values = dict(
        connection_alias="shared-vector",
        table="chunks",
        namespace="knowledge",
        isolation=KnowledgeIsolation.FILTERED_SHARED_LOCATION,
        required_filters=(("initiative_id", INITIATIVE), ("knowledge_source_id", "architecture")),
        caller_filters=(),
        query="confirmation",
        top_k=8,
    )
    values.update(changes)
    return PhysicalQuery(**values)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr("ai_dlc.deployment.control_plane._stdout_line", lambda line: None)
    monkeypatch.setattr(logging.getLogger("ai_dlc.trace"), "disabled", True)
    return StagingWorld(tmp_path)


def retrieve(world, *, principal=DANA, **request):
    request.setdefault("sources", ("architecture",))
    request.setdefault("query", "confirmation")
    request.setdefault("initiative_id", INITIATIVE)
    knowledge = world.hosts[next(iter(world.hosts))].deps.knowledge
    return knowledge.retrieve(RetrievalRequest(**request), principal)


# -- the statement -------------------------------------------------------------------------------


def test_every_filter_is_in_where_ahead_of_the_vector_ordering_and_its_limit():
    sql, parameters = build_statement(physical(), [0.5, 0.25], "titan-v2-1024")
    where, ordering = sql.index(" WHERE "), sql.index(" ORDER BY ")
    assert where < ordering < sql.index(" LIMIT ")
    filters = sql[where:ordering]
    assert '"initiative_id" = %s' in filters and '"knowledge_source_id" = %s' in filters
    assert '"embedding_profile" = %s' in filters
    assert 'FROM "knowledge"."chunks"' in sql
    assert parameters == (
        "[0.5,0.25]", INITIATIVE, "architecture", "titan-v2-1024", "[0.5,0.25]", 8
    )  # fmt: skip


def test_values_are_always_bound_parameters_never_statement_text():
    hostile = "x' OR '1'='1"
    query = physical(
        query=f"'; DROP TABLE chunks; -- {hostile}",
        caller_filters=(("document_id", hostile), ("path_prefix", "src/%_\\")),
    )
    sql, parameters = build_statement(query, [0.1], "profile")
    assert hostile not in sql and "DROP" not in sql
    assert hostile in parameters
    assert "src/\\%\\_\\\\%" in parameters  # wildcards in a prefix are literal


@pytest.mark.parametrize(
    "changes",
    [
        {"table": 'chunks"; DROP TABLE chunks; --'},
        {"namespace": "knowledge.other"},
        {"table": "x" * 64},
        {"required_filters": (("initiative_id", INITIATIVE), ("a b", "x"))},
        {"caller_filters": (('document_id" OR 1=1 --', "x"),)},
    ],
)
def test_identifiers_that_are_not_plain_names_are_refused(changes):
    with pytest.raises(ValueError):
        build_statement(physical(**changes), [0.1], "profile")


def test_a_query_without_an_initiative_filter_is_never_built():
    query = physical(required_filters=(("knowledge_source_id", "architecture"),))
    with pytest.raises(ValueError, match="initiative filter"):
        build_statement(query, [0.1], "profile")


def test_the_fake_database_would_expose_a_missing_filter():
    """Guards the guard: an unfiltered statement really does return another initiative's row."""
    database = FakePostgres()
    database.add(INITIATIVE, "architecture", "ours")
    database.add(OTHER, "architecture", "theirs")
    cursor = database.connect(_Login()).cursor()
    cursor.execute(
        'SELECT x FROM t WHERE "source_class" = %s ORDER BY e LIMIT %s',
        ("v", "design_document", "v", 10),
    )
    assert len(cursor.fetchall()) == 2


class _Login:
    def reveal(self, name):
        return {"username": "u", "password": "canary-db-password-7f3a"}[name]


# -- shared table, shared index: cross-initiative leakage ----------------------------------------


def test_another_initiatives_rows_in_the_same_table_are_never_returned(world):
    world.postgres.add(OTHER, "architecture", "FIELD-OPERATIONS-ONLY: depot door codes")
    world.postgres.add(OTHER, "runbooks", "FIELD-OPERATIONS-ONLY: escalation numbers")
    result = retrieve(world, top_k=50)
    assert [chunk.metadata.initiative_id for chunk in result.chunks] == [INITIATIVE]
    assert "FIELD-OPERATIONS-ONLY" not in result.model_dump_json()
    sql, parameters = next(s for s in world.postgres.statements if s[0].startswith("SELECT"))
    assert parameters[1:3] == (INITIATIVE, "architecture")


def test_a_caller_cannot_widen_the_search_through_filters_or_source_names(world):
    world.postgres.add(OTHER, "architecture", "theirs")
    for filters in ({"initiative_id": OTHER}, {"knowledge_source_id": "runbooks"}):
        with pytest.raises(ValueError):
            retrieve(world, filters=filters)
    with pytest.raises(KnowledgeError) as unknown:
        retrieve(world, sources=("runbooks",))  # not a source of this initiative
    with pytest.raises(KnowledgeError) as foreign:
        retrieve(world, initiative_id=OTHER)  # not a member there
    assert unknown.value.code == "knowledge_source_not_found"
    assert foreign.value.code == "authorization_failed"
    assert not any(s[0].startswith("SELECT") for s in world.postgres.statements)


def test_a_row_the_store_returns_outside_the_filters_voids_the_whole_result(world):
    """If the database ever ignored a filter, the service returns nothing rather than a leak."""
    world.postgres.add(OTHER, "architecture", "theirs")
    original = world.search._run

    def unfiltered(secret, sql, parameters):
        original(secret, sql, parameters)
        return [
            (row["content"], 0.9, *(row[name] for name in _columns()))
            for row in world.postgres.rows
        ]

    world.search._run = unfiltered
    with pytest.raises(KnowledgeError) as raised:
        retrieve(world)
    assert raised.value.code == "knowledge_isolation_violation"


def _columns():
    from ai_dlc.application.knowledge.models import ChunkMetadata

    return tuple(ChunkMetadata.model_fields)


def test_vectors_from_another_embedding_profile_are_not_compared(world):
    world.postgres.add(INITIATIVE, "architecture", "old space", embedding_profile="older-model")
    assert [chunk.text for chunk in retrieve(world).chunks] == [
        "Confirmations call the email provider."
    ]


def test_each_query_is_read_only_bounded_and_closes_its_connection(world):
    retrieve(world)
    statements = [sql for sql, _ in world.postgres.statements]
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert statements[1].startswith("SET LOCAL statement_timeout = ")
    assert statements[2] == "SET LOCAL hnsw.iterative_scan = strict_order"
    assert world.postgres.closed == 1


def test_a_database_failure_is_reported_as_unavailable_without_detail(world):
    def broken(secret):
        raise RuntimeError('FATAL: no pg_hba.conf entry for host "10.0.3.7", user "aidlc_reader"')

    world.search._connect = broken
    with pytest.raises(KnowledgeError) as raised:
        retrieve(world)
    assert raised.value.code == "knowledge_unavailable"
    assert "10.0.3.7" not in str(raised.value) and raised.value.__cause__ is None
