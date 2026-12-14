"""AIDLC-101: the retrieval port resolves Resource Bindings before any vector query.

The vector store is a fake. No PostgreSQL adapter exists yet; these tests fix the rules
one must obey.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_resource_bindings import FIELD, PRINCIPAL, TRAVEL, context, key, registry

from ai_dlc.application.knowledge import (
    ChunkMetadata,
    Hit,
    KnowledgeError,
    KnowledgeService,
    RetrievalRequest,
)
from ai_dlc.application.resource_bindings.models import (
    KnowledgeBinding,
    KnowledgeIsolation,
    MetadataFilter,
    ResourceType,
)
from ai_dlc.domain.identity import Principal, ToolPermission

TID, FID = TRAVEL.initiative.id, FIELD.initiative.id
T_SOURCE, F_SOURCE = TRAVEL.knowledge.sources[0].id, FIELD.knowledge.sources[0].id
OTHER = Principal("person-2", "test")


def chunk(initiative, source, text, score, **changes):
    fields = {
        "initiative_id": initiative,
        "knowledge_source_id": source,
        "source_class": "design_document",
        "document_id": "adr-7",
        "revision": "v3",
        "content_sha256": "a" * 64,
        "chunk_index": 0,
        "ingestion_id": "ing-1",
        "ingested_at": datetime(2026, 12, 1, tzinfo=UTC),
        "embedding_profile": "text-embed-v1-1024",
        **changes,
    }
    return Hit(text=text, score=score, metadata=ChunkMetadata(**fields))


class Store:
    """One shared table holding both initiatives' rows; honours filters unless `leaky`."""

    def __init__(self, rows, leaky=False):
        self.rows, self.leaky, self.queries = rows, leaky, []

    def search(self, query):
        self.queries.append(query)
        wanted = dict(query.required_filters) | dict(query.caller_filters)
        return [
            row
            for row in self.rows
            if self.leaky or all(row.metadata.model_dump().get(k) == v for k, v in wanted.items())
        ]


class Contexts:
    """Membership: PRINCIPAL belongs to both initiatives, nobody else to any."""

    def __init__(self, permissions=frozenset(ToolPermission)):
        self.permissions = permissions

    def resolve(self, selection):
        profile = {TID: TRAVEL, FID: FIELD}.get(selection.initiative_id)
        if selection.principal != PRINCIPAL or profile is None:
            raise PermissionError("not a member")
        return SimpleNamespace(
            resolution=context(profile, permissions=self.permissions), initiative_revision=1
        )


def shared(initiative):
    return KnowledgeBinding(
        "shared-vector",
        "chunks",
        KnowledgeIsolation.FILTERED_SHARED_LOCATION,
        mandatory_filters=(MetadataFilter("initiative_id", initiative),),
    )


def world(
    rows=None, *, leaky=False, travel=None, field=None, permissions=frozenset(ToolPermission)
):
    bindings, _ = registry()
    bindings.register(
        key(TRAVEL, ResourceType.KNOWLEDGE, T_SOURCE), travel or shared(TID), correlation_id="c"
    )
    bindings.register(
        key(FIELD, ResourceType.KNOWLEDGE, F_SOURCE), field or shared(FID), correlation_id="c"
    )
    store = Store(
        rows
        if rows is not None
        else [
            chunk(TID, T_SOURCE, "travel design", 0.9),
            chunk(TID, T_SOURCE, "travel code", 0.7, source_class="code", repository="travel-api",
                  document_id=None, path="src/a.py"),
            chunk(FID, F_SOURCE, "field runbook", 0.99),
        ],
        leaky,
    )  # fmt: skip
    return KnowledgeService(Contexts(permissions), bindings, store, environment="dev"), store


def ask(service, initiative=TID, sources=(T_SOURCE,), principal=PRINCIPAL, **fields):
    return service.retrieve(
        RetrievalRequest(initiative_id=initiative, sources=sources, query="how", **fields),
        principal,
    )


def code(call):
    with pytest.raises(KnowledgeError) as error:
        call()
    return error.value.code


def test_logical_source_resolves_to_a_filtered_physical_query():
    service, store = world()
    result = ask(service)
    assert [c.text for c in result.chunks] == ["travel design", "travel code"]
    (query,) = store.queries
    # Physical names come from the binding; the request named only the logical source.
    assert (query.connection_alias, query.table, query.namespace) == (
        "shared-vector",
        "chunks",
        None,
    )
    assert query.required_filters == (("initiative_id", TID), ("knowledge_source_id", T_SOURCE))
    # The response carries logical identity and provenance, and no physical names.
    dumped = result.model_dump_json()
    assert "shared-vector" not in dumped and '"table"' not in dumped
    assert result.chunks[0].metadata.revision == "v3"
    assert {c.knowledge_source_id for c in result.chunks} == {T_SOURCE}

    code_only = ask(service, filters={"source_class": "code"})
    assert [c.text for c in code_only.chunks] == ["travel code"]
    assert store.queries[-1].caller_filters == (("source_class", "code"),)
    assert [c.text for c in ask(service, top_k=1).chunks] == ["travel design"]


def test_the_same_request_works_on_every_topology_without_the_caller_knowing():
    for binding, expected in (
        (shared(TID), ("shared-vector", "chunks", None)),
        (
            KnowledgeBinding(
                "shared-vector", "chunks", KnowledgeIsolation.SEPARATE_LOCATION, "travel"
            ),
            ("shared-vector", "chunks", "travel"),
        ),
        (
            KnowledgeBinding("travel-vector", "chunks", KnowledgeIsolation.DEDICATED_INSTANCE),
            ("travel-vector", "chunks", None),
        ),
    ):
        service, store = world(travel=binding, field=KnowledgeBinding(
            "field-vector", "chunks", KnowledgeIsolation.DEDICATED_INSTANCE
        ))  # fmt: skip
        assert [c.text for c in ask(service).chunks] == ["travel design", "travel code"]
        query = store.queries[-1]
        assert (query.connection_alias, query.table, query.namespace) == expected
        # The initiative filter is applied even where the location is already dedicated.
        assert ("initiative_id", TID) in query.required_filters


def test_cross_initiative_retrieval_is_impossible_on_a_shared_index():
    service, store = world()
    # A member of both initiatives still gets only the selected initiative's rows.
    assert {c.metadata.initiative_id for c in ask(service).chunks} == {TID}
    assert [c.text for c in ask(service, FID, (F_SOURCE,)).chunks] == ["field runbook"]
    # Another initiative's logical source cannot be named from this one.
    assert code(lambda: ask(service, TID, (F_SOURCE,))) == "knowledge_source_not_found"
    assert code(lambda: ask(service, TID, (T_SOURCE, F_SOURCE))) == "knowledge_source_not_found"
    assert code(lambda: ask(service, TID, ("no-such-source",))) == "knowledge_source_not_found"
    assert len(store.queries) == 2  # refused requests never reached the store
    # Not a member: refused before any binding is resolved.
    assert code(lambda: ask(service, principal=OTHER)) == "authorization_failed"
    assert code(lambda: ask(service, "unknown-initiative")) == "authorization_failed"
    # The caller cannot widen or replace the isolation filters.
    for filters in ({"initiative_id": FID}, {"knowledge_source_id": F_SOURCE}, {"table": "x"}):
        with pytest.raises(ValueError):
            RetrievalRequest(initiative_id=TID, sources=(T_SOURCE,), query="q", filters=filters)

    # A store that ignores the filters is caught: nothing is returned at all.
    leaky, _ = world(leaky=True)
    assert code(lambda: ask(leaky)) == "knowledge_isolation_violation"
    # So is a row filed under the right initiative but another logical source.
    mislabeled, _ = world([chunk(TID, "other-source", "x", 0.5)], leaky=True)
    assert code(lambda: ask(mislabeled)) == "knowledge_isolation_violation"


def test_permission_scope_and_store_failures_fail_closed():
    without, store = world(permissions=frozenset({ToolPermission.ARTIFACT_READ}))
    assert code(lambda: ask(without)) == "knowledge_source_not_found"
    assert store.queries == []

    service, store = world()
    store.search = lambda query: (_ for _ in ()).throw(RuntimeError("connection refused: db-host"))
    with pytest.raises(KnowledgeError) as error:
        ask(service)
    assert error.value.code == "knowledge_unavailable" and "db-host" not in str(error.value)

    # Telemetry sees the failure, and a failing observer never changes the outcome.
    class Seen(list):
        def retrieval(self, trace):
            self.append((trace.mode, trace.error_code, dict(trace.candidates)))
            raise RuntimeError("telemetry is down")

    service.observers = (seen := Seen(),)
    assert code(lambda: ask(service)) == "knowledge_unavailable"
    assert seen == [("semantic", "knowledge_unavailable", {})]

    # A caller filter may not contradict a filter the binding makes mandatory.
    pinned = KnowledgeBinding(
        "shared-vector",
        "chunks",
        KnowledgeIsolation.FILTERED_SHARED_LOCATION,
        mandatory_filters=(
            MetadataFilter("initiative_id", TID),
            MetadataFilter("source_class", "design_document"),
        ),
    )
    service, store = world(travel=pinned)
    assert [c.text for c in ask(service).chunks] == ["travel design"]
    assert code(lambda: ask(service, filters={"source_class": "code"})) == "invalid_request"


def test_chunk_metadata_requires_identity_and_provenance():
    good = chunk(TID, T_SOURCE, "x", 0.1).metadata
    assert good.document_id == "adr-7" and good.repository is None
    base = good.model_dump()
    for change in (
        {"document_id": None},  # no source identity
        {"repository": "repo"},  # two identities
        {"source_class": "code"},  # code needs a repository
        {"content_sha256": "short"},
        {"revision": ""},
        {"ingested_at": datetime(2026, 12, 1)},
        {"source_class": "tweets"},
        {"owner_email": "a@b.c"},
    ):
        with pytest.raises(ValueError):
            ChunkMetadata(**{**base, **change})
    for name in ("initiative_id", "knowledge_source_id", "embedding_profile", "ingestion_id"):
        with pytest.raises(ValueError):
            ChunkMetadata(**{k: v for k, v in base.items() if k != name})


def test_knowledge_package_is_independent_of_operational_state():
    import ast
    from pathlib import Path

    package = Path(__file__).resolve().parents[1] / "src/ai_dlc/application/knowledge"
    imported = {
        node.module
        for path in package.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    forbidden = ("workspace", "workflow", "artifacts", "adapters", "dynamodb", "audit")
    assert not [m for m in imported if any(part in m.split(".") for part in forbidden)]
