"""Hybrid retrieval through the deployed composition, on PostgreSQL with pgvector.

Everything between the request and the database is the code an agent runs: the deployment
configuration, ``build_agent_dependencies``, the Knowledge Service, ``PgVectorSearch`` with the
Cohere query embedder, the BM25 statement, fusion and ``BedrockReranker``. The database is a
real server with the checked-in SQL applied. Only Amazon Bedrock is a double (see
``support/retrieval.py``), so orderings that come from the embedding or the reranker are
behaviour checks; orderings that come from BM25 are real.

Needs ``AIDLC_TEST_POSTGRES_URL`` (see ``support/postgres.py``); skipped, and reported as
skipped, without it.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from support.deployment import ENVIRONMENT, StagingWorld
from support.postgres import ROOT, Database, plain_connect, requires_postgres
from support.retrieval import (
    BY_KEY,
    CORPUS,
    EMBED_MODEL,
    INITIATIVE,
    INSERT,
    OTHER,
    PROFILE,
    QUESTIONS,
    RERANK_ARN,
    Chunk,
    CohereBedrock,
    RerankDouble,
    key_of,
    load,
    row,
)

from ai_dlc.application.agent_harness import Invocation
from ai_dlc.application.agent_harness.context import create_agent_context
from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection
from ai_dlc.application.knowledge import KnowledgeError, RetrievalRequest
from ai_dlc.application.knowledge.harness import KnowledgeToolProvider
from ai_dlc.application.resource_bindings.models import MetadataFilter
from ai_dlc.domain.identity import Capability, Principal

pytestmark = requires_postgres
DANA = Principal("dana", "oidc")
BOTH = ("architecture", "codebase")
COHERE = {
    "AIDLC_DEPLOY_EMBEDDING_MODEL_ID": EMBED_MODEL,
    "AIDLC_DEPLOY_EMBEDDING_PROFILE": PROFILE,
    "AIDLC_DEPLOY_EMBEDDING_DIMENSIONS": "1024",
}
HYBRID = {**COHERE, "AIDLC_DEPLOY_RETRIEVAL_MODE": "hybrid"}
INVALID = "rerank_invalid_response"
RERANKED = {
    **HYBRID,
    "AIDLC_DEPLOY_RERANK_MODEL_ARN": RERANK_ARN,
    "AIDLC_DEPLOY_RETRIEVAL_SETTINGS": json.dumps({"rerank_timeout_ms": 400}),
}


class Traces:
    def __init__(self):
        self.seen = []

    def retrieval(self, trace):
        self.seen.append(trace)

    @property
    def last(self):
        return self.seen[-1]


class World:
    """One agent host built by the deployment code, over the real database."""

    def __init__(self, tmp_path, database, environ, *, rerank: bool):
        self.database = database
        self.bedrock = CohereBedrock()
        self.rerank = RerankDouble() if rerank else None
        self.statements: list[str] = []
        self.staging = StagingWorld(
            tmp_path,
            environ=environ,
            bedrock=self.bedrock,
            rerank=self.rerank,
            connect=self.connect,
            connection={**database.reader_fields(), "engine": "postgres"},
        )
        self.knowledge = self.staging.hosts[Capability.INVESTIGATION].deps.knowledge
        self.traces = Traces()
        self.knowledge.observers = (*self.knowledge.observers, self.traces)

    def connect(self, secret):
        connection = plain_connect(secret)
        statements = self.statements

        class Recording:
            def cursor(self):
                cursor = connection.cursor()
                execute = cursor.execute

                def recorded(sql, parameters=()):
                    statements.append(sql)
                    return execute(sql, parameters)

                cursor.execute = recorded
                return cursor

            def __getattr__(self, name):
                return getattr(connection, name)

        return Recording()

    def reset(self):
        self.bedrock.embeddings.clear()
        self.bedrock.fail_embedding = None
        self.statements.clear()
        self.traces.seen.clear()
        if self.rerank is not None:
            self.rerank.calls.clear()
            self.rerank.reply = None

    def retrieve(self, query, *, sources=BOTH, top_k=5, principal=DANA, **request):
        request.setdefault("initiative_id", INITIATIVE)
        return self.knowledge.retrieve(
            RetrievalRequest(sources=sources, query=query, top_k=top_k, **request), principal
        ).chunks

    def keys(self, query, **request):
        return [key_of(chunk) for chunk in self.retrieve(query, **request)]


@pytest.fixture(scope="module")
def database():
    database = Database()
    database.reset("knowledge.sql", "knowledge-lexical.sql")
    load(database)
    return database


@pytest.fixture(scope="module")
def worlds(database, tmp_path_factory):
    patch = pytest.MonkeyPatch()
    for module in ("control_plane", "agents"):
        patch.setattr(f"ai_dlc.deployment.{module}._stdout_line", lambda line: None)
    patch.setattr(logging.getLogger("ai_dlc.trace"), "disabled", True)
    made = {
        name: World(tmp_path_factory.mktemp(name), database, environ, rerank=rerank)
        for name, environ, rerank in (
            ("semantic", COHERE, False),
            ("fused", HYBRID, False),
            ("reranked", RERANKED, True),
        )
    }
    yield made
    patch.undo()


@pytest.fixture
def semantic(worlds):
    worlds["semantic"].reset()
    return worlds["semantic"]


@pytest.fixture
def fused(worlds):
    worlds["fused"].reset()
    return worlds["fused"]


@pytest.fixture
def reranked(worlds):
    worlds["reranked"].reset()
    return worlds["reranked"]


def stored(database, chunk: Chunk) -> dict:
    columns = (
        "initiative_id, knowledge_source_id, source_class, repository, document_id, path, "
        "revision, content_sha256, chunk_index, ingestion_id, embedding_profile, language, content"
    )
    (found,) = database.run(
        f"SELECT {columns} FROM knowledge.chunks WHERE initiative_id = %s AND "
        "knowledge_source_id = %s AND path = %s AND chunk_index = %s AND ingestion_id = 'seed-1'",
        (chunk.initiative, chunk.source, chunk.path, chunk.index),
    )
    return dict(zip(columns.split(", "), found, strict=True))


# -- what each leg contributes -------------------------------------------------------------------


def test_the_deployed_agent_is_composed_for_hybrid_retrieval_with_cohere_models(reranked):
    from ai_dlc.adapters.knowledge.cohere_query import CohereQueryEmbedder
    from ai_dlc.adapters.knowledge.pgvector import PgVectorSearch
    from ai_dlc.adapters.knowledge.rerank import BedrockReranker

    knowledge = reranked.knowledge
    assert isinstance(knowledge.search, PgVectorSearch)
    assert isinstance(knowledge.search._embedder, CohereQueryEmbedder)
    assert knowledge.hybrid is not None and knowledge.hybrid.mode == "hybrid_rerank"
    assert isinstance(knowledge.hybrid._reranker, BedrockReranker)
    settings = knowledge.hybrid.settings
    assert (settings.candidates_per_leg, settings.rerank_candidates) == (30, 20)
    assert (settings.budget_ms, settings.rerank_timeout_ms) == (8000, 400)
    # No statement of a hybrid request may outlast its budget, whatever the adapter's default.
    assert knowledge.search._timeout == 8000 and knowledge.search._lexical_timeout == 3000


def test_questions_are_embedded_through_retrieval_s_own_client_when_one_is_built(fused, tmp_path):
    from ai_dlc.deployment.agents import build_agent_dependencies

    platform = fused.staging.platform
    retrieval = CohereBedrock()
    bound = replace(platform, clients=replace(platform.clients, bedrock_retrieval=retrieval))
    knowledge = build_agent_dependencies(
        bound, workspace_root=tmp_path, connect=fused.connect
    ).knowledge
    fused.reset()
    request = RetrievalRequest(
        initiative_id=INITIATIVE, sources=BOTH, query="how long do we keep a reservation"
    )
    assert knowledge.retrieve(request, DANA).chunks
    # One embedding, sent by the retrieval client; the generation client was not asked.
    assert len(retrieval.embeddings) == 1 and fused.bedrock.embeddings == []


def lexical_keys(world, text, sources=BOTH) -> list[str]:
    """The BM25 leg alone, merged across sources by score."""
    legs = world.knowledge.search.lexical([query for _, query in physical(world, text, sources)])
    hits = sorted((hit for hits in legs for hit in hits), key=lambda hit: -hit.score)
    return [lexical_key(hit) for hit in hits]


@pytest.mark.parametrize(
    "question",
    [question for question in QUESTIONS if question.kind == "exact"],
    ids=lambda question: question.text,
)
def test_an_exact_identifier_path_or_error_code_is_found_by_bm25(fused, semantic, question):
    size = len(question.relevant)
    # BM25 ranks exactly the chunks that contain it first...
    assert set(lexical_keys(fused, question.text)[:size]) == question.relevant
    # ...and they reach the fused result,
    assert question.relevant <= set(fused.keys(question.text, top_k=size + 2))
    # which the vector search alone does not deliver: an identifier it never saw is noise to it.
    assert not question.relevant <= set(semantic.keys(question.text, top_k=size + 2))


@pytest.mark.parametrize(
    "question",
    [question for question in QUESTIONS if question.kind == "paraphrase"],
    ids=lambda question: question.text[:40],
)
def test_a_paraphrased_question_is_found_by_the_semantic_leg(fused, question):
    assert question.relevant & set(fused.keys(question.text, top_k=3))
    assert fused.traces.last.candidates["semantic"] > 0


def lexical_key(hit) -> str:
    return next(
        chunk.key
        for chunk in CORPUS
        if (chunk.initiative, chunk.source, chunk.path, chunk.index)
        == (
            hit.metadata.initiative_id,
            hit.metadata.knowledge_source_id,
            hit.metadata.path,
            hit.metadata.chunk_index,
        )
    )


def physical(world, text, sources=BOTH, top_k=30):
    """The authorized queries the service would hand the search for this request."""
    trusted = world.staging.platform.contexts.resolve(
        AuthenticatedRuntimeSelection(DANA, INITIATIVE, ENVIRONMENT, uuid4().hex)
    )
    request = RetrievalRequest(initiative_id=INITIATIVE, sources=sources, query=text, top_k=top_k)
    return [(source, world.knowledge._physical(request, source, trusted)) for source in sources]


def test_candidates_from_two_sources_are_fused_into_one_ranking(fused):
    chunks = fused.retrieve("why did the reservation fail with BKG-4091", top_k=4)
    assert {key_of(chunk) for chunk in chunks[:2]} == {"error-catalogue", "holds-module"}
    assert {chunk.knowledge_source_id for chunk in chunks[:2]} == {"architecture", "codebase"}
    assert [chunk.score for chunk in chunks] == sorted((c.score for c in chunks), reverse=True)
    trace = fused.traces.last
    assert trace.mode == "hybrid" and trace.sources == 2 and not trace.degraded
    assert trace.candidates["semantic"] > 0 and trace.candidates["lexical"] > 0


def test_a_chunk_found_by_both_legs_is_one_candidate_with_both_contributions(fused):
    chunks = fused.retrieve("the seat hold expired", sources=("architecture",), top_k=8)
    keys = [key_of(chunk) for chunk in chunks]
    assert len(keys) == len(set(keys))
    trace = fused.traces.last
    both = trace.candidates["semantic"] + trace.candidates["lexical"]
    assert trace.candidates["fused"] < both  # the overlap was merged, not listed twice
    # Found by both legs at rank 1 or 2: more than any single-leg candidate can score.
    assert chunks[0].score > 1 / 61


def test_identical_text_in_different_documents_revisions_and_positions_stays_distinct(
    fused, database
):
    text = "Zebra crossing policy ZX-77 applies to every airport transfer."
    twins = [
        Chunk("twin-a", "architecture", "twins/a.md", 0, text),
        Chunk("twin-b", "architecture", "twins/b.md", 0, text),
        Chunk("twin-b2", "architecture", "twins/b.md", 1, text),
        Chunk("twin-a-old", "architecture", "twins/a.md", 0, text, revision="v0"),
    ]
    load(database, twins, ingestion="twins")
    try:
        first = fused.retrieve("ZX-77", sources=("architecture",), top_k=10)
        again = fused.retrieve("ZX-77", sources=("architecture",), top_k=10)
        found = [(c.metadata.path, c.metadata.revision, c.metadata.chunk_index) for c in first]
        # Four stored chunks, four results. They tie in both legs, so identity decides their
        # ranks, and the order is the same on every call.
        assert found[:4] == [
            ("twins/a.md", "v0", 0),
            ("twins/a.md", "v1", 0),
            ("twins/b.md", "v1", 0),
            ("twins/b.md", "v1", 1),
        ]
        legs = fused.knowledge.search.lexical(
            [query for _, query in physical(fused, "ZX-77", ("architecture",))]
        )
        assert len(legs[0]) == 4 and len({hit.score for hit in legs[0]}) == 1
        assert len({chunk.metadata.content_sha256 for chunk in first[:4]}) == 1
        assert [c.model_dump() for c in first] == [c.model_dump() for c in again]
    finally:
        database.run("DELETE FROM knowledge.chunks WHERE ingestion_id = 'twins'")


def test_one_query_embedding_serves_every_source_of_a_request(fused):
    fused.retrieve("how long is a seat held", sources=BOTH)
    (call,) = fused.bedrock.embeddings
    assert call["modelId"] == EMBED_MODEL
    assert call["input_type"] == "search_query" and call["output_dimension"] == 1024
    assert call["embedding_types"] == ["float"] and len(call["texts"]) == 1
    lexical = [sql for sql in fused.statements if "lexical_terms" in sql]
    vector = [sql for sql in fused.statements if "<=>" in sql]
    assert len(lexical) == len(vector) == 2  # one of each per source


def test_sql_bm25_scores_equal_a_reference_implementation_of_the_formula(fused, database):
    """Okapi BM25 with Lucene's idf, computed here from the stored terms of the same scope."""
    import math

    k1, b = 1.2, 0.75
    for source in BOTH:
        documents = {
            (row_[0], row_[1]): row_[2]
            for row_ in database.run(
                "SELECT path, chunk_index, knowledge.lexical_terms(path || E'\\n' || content) "
                "FROM knowledge.chunks WHERE initiative_id = %s AND knowledge_source_id = %s",
                (INITIATIVE, source),
            )
        }
        count = len(documents)
        average = sum(len(terms) for terms in documents.values()) / count
        for question in ("seat hold expired BKG-4091", "confirmation code", "src/booking/holds.py"):
            wanted = set(database.run("SELECT knowledge.lexical_terms(%s)", (question,))[0][0])
            expected = {}
            for key, terms in documents.items():
                score = 0.0
                for term in wanted:
                    frequency = terms.count(term)
                    containing = sum(term in other for other in documents.values())
                    if frequency:
                        idf = math.log(1 + (count - containing + 0.5) / (containing + 0.5))
                        length = 1 - b + b * len(terms) / average
                        score += idf * frequency * (k1 + 1) / (frequency + k1 * length)
                if score:
                    expected[key] = score
            (hits,) = fused.knowledge.search.lexical(
                [query for _, query in physical(fused, question, (source,))]
            )
            found = {(hit.metadata.path, hit.metadata.chunk_index): hit.score for hit in hits}
            assert found.keys() == expected.keys() and found, (source, question)
            for key, score in expected.items():
                assert found[key] == pytest.approx(score, rel=1e-9), (source, question, key)
            assert [hit.score for hit in hits] == sorted(found.values(), reverse=True)


# -- reranking -----------------------------------------------------------------------------------


def test_the_reranker_reorders_the_fused_shortlist_and_attribution_is_untouched(
    reranked, fused, database
):
    question = "what does PAY-2207 mean for the customer's card"
    before = fused.retrieve(question, top_k=6)

    def reversed_order(request):
        size = len(request["sources"])
        return {
            "results": [
                {"index": index, "relevanceScore": 0.9 - 0.01 * place}
                for place, index in enumerate(reversed(range(size)))
            ]
        }

    reranked.rerank.reply = reversed_order
    after = reranked.retrieve(question, top_k=6)
    (call,) = reranked.rerank.calls
    sent = [s["inlineDocumentSource"]["textDocument"]["text"] for s in call["sources"]]
    # The shortlist went out in fused order, each chunk under its path, and came back in the
    # reranker's order.
    assert sent[:6] == [f"{chunk.metadata.path}\n\n{chunk.text}" for chunk in before]
    assert [f"{c.metadata.path}\n\n{c.text}" for c in after] == list(reversed(sent))[:6]
    assert [chunk.score for chunk in after] == pytest.approx([0.9 - 0.01 * i for i in range(6)])
    config = call["rerankingConfiguration"]
    assert config["type"] == "BEDROCK_RERANKING_MODEL"
    bedrock = config["bedrockRerankingConfiguration"]
    assert bedrock["modelConfiguration"] == {"modelArn": RERANK_ARN}
    assert bedrock["numberOfResults"] == len(sent) <= 20
    assert call["queries"] == [{"type": "TEXT", "textQuery": {"text": question}}]
    trace = reranked.traces.last
    assert trace.reranked and trace.mode == "hybrid_rerank" and not trace.degraded
    assert trace.rerank_model == "cohere.rerank-v3-5:0"
    assert trace.candidates["rerank_input"] == len(sent)
    # Every returned chunk still carries the stored row's provenance, whatever its new place.
    for chunk in after:
        row_ = stored(database, BY_KEY[key_of(chunk)])
        metadata = chunk.metadata.model_dump()
        assert chunk.text == row_.pop("content")
        assert {name: metadata[name] for name in row_} == row_
        assert chunk.knowledge_source_id == row_["knowledge_source_id"]


def test_reranking_promotes_the_relevant_chunk_the_fused_order_ranked_lower(reranked, fused):
    """Fusion alone can put a lexical false friend first; the reranker corrects it."""
    question = "at what moment is the card charged"
    # BM25 matches "card" and "charged" in the baggage note, and fusion puts it first.
    assert fused.keys(question, top_k=3) == ["baggage", "refunds", "payment-capture"]
    assert reranked.keys(question, top_k=3)[0] == "payment-capture"
    assert len(reranked.rerank.calls) == 1 and reranked.traces.last.reranked


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (RuntimeError("ThrottlingException: slow down"), "rerank_unavailable"),
        (lambda request: {}, INVALID),
        (lambda request: {"results": "nothing"}, INVALID),
        (lambda request: {"results": [{"index": 0, "relevanceScore": 1}]}, INVALID),
        (
            lambda request: {
                "results": [{"index": 0, "relevanceScore": 0.9} for _ in request["sources"]]
            },
            INVALID,
        ),
        (
            lambda request: {
                "results": [
                    {"index": index + 1, "relevanceScore": 0.5}
                    for index in range(len(request["sources"]))
                ]
            },
            INVALID,
        ),
        (
            lambda request: {
                "results": [
                    {"index": index, "relevanceScore": float("nan")}
                    for index in range(len(request["sources"]))
                ]
            },
            INVALID,
        ),
        (
            lambda request: {
                "results": [
                    {"index": str(index), "relevanceScore": 0.5}
                    for index in range(len(request["sources"]))
                ]
            },
            INVALID,
        ),
        (
            lambda request: {
                "nextToken": "more",
                "results": [
                    {"index": index, "relevanceScore": 0.5}
                    for index in range(len(request["sources"]))
                ],
            },
            INVALID,
        ),
        (lambda request: time.sleep(1.5) or {"results": []}, "rerank_timeout"),
    ],
    ids=[
        "service-error", "empty", "not-a-list", "too-few", "duplicate-index", "index-out-of-range",
        "nan-score", "index-not-an-integer", "partial-page", "timeout",
    ],
)  # fmt: skip
def test_a_reranker_that_fails_or_answers_badly_falls_back_to_the_fused_order(
    reranked, fused, reply, reason
):
    question = "what does PAY-2207 mean for the customer's card"
    expected = [chunk.model_dump() for chunk in fused.retrieve(question, top_k=5)]
    reranked.rerank.reply = reply
    started = time.monotonic()
    answered = [chunk.model_dump() for chunk in reranked.retrieve(question, top_k=5)]
    assert answered == expected
    assert time.monotonic() - started < 1.2  # the timeout is enforced, not waited out
    trace = reranked.traces.last
    assert trace.degraded == [reason] and trace.outcome == "degraded" and not trace.reranked


# -- isolation ------------------------------------------------------------------------------------


@pytest.mark.parametrize("question", QUESTIONS, ids=lambda question: question.text[:32])
def test_another_initiative_s_chunks_are_excluded_from_both_legs(reranked, question):
    """The other initiative's rows match every question better than the caller's own."""
    queries = [query for _, query in physical(reranked, question.text)]
    search = reranked.knowledge.search
    for leg in (search.semantic(queries), search.lexical(queries)):
        hits = [hit for per_source in leg for hit in per_source]
        assert all(hit.metadata.initiative_id == INITIATIVE for hit in hits)
    chunks = reranked.retrieve(question.text, top_k=20)
    assert chunks and all(chunk.metadata.initiative_id == INITIATIVE for chunk in chunks)
    assert not any("99" in text for text in reranked.rerank.documents)
    for sql in reranked.statements:
        if "FROM" in sql and "chunks" in sql:
            assert '"initiative_id" = %s' in sql and '"knowledge_source_id" = %s' in sql


def test_bm25_statistics_of_one_initiative_do_not_move_another_s_ranking(fused, database):
    queries = [query for _, query in physical(fused, "seat hold BKG-4091")]
    before = [(h.score, h.text) for leg in fused.knowledge.search.lexical(queries) for h in leg]
    noise = [
        Chunk(f"noise-{n}", "architecture", f"noise/{n}.md", 0,
              "seat hold BKG-4091 " * (n + 1), initiative=OTHER)
        for n in range(40)
    ]  # fmt: skip
    load(database, noise, ingestion="noise")
    try:
        after = [(h.score, h.text) for leg in fused.knowledge.search.lexical(queries) for h in leg]
        assert after == before and before
        counts = dict(
            database.run(
                "SELECT initiative_id, chunk_count FROM knowledge.chunks_lexical_corpus "
                "WHERE knowledge_source_id = 'architecture'"
            )
        )
        assert counts[OTHER] == 41 and counts[INITIATIVE] == 9
    finally:
        database.run("DELETE FROM knowledge.chunks WHERE ingestion_id = 'noise'")


class RepositoryBound:
    """The platform's own binding resolution, with the codebase binding restricted to one
    repository by a mandatory filter. Authorization and everything else stay the real ones."""

    def __init__(self, inner, repository: str):
        self.inner, self.repository = inner, repository

    def resolve(self, reference, **context):
        resolved = self.inner.resolve(reference, **context)
        if reference.logical_resource_id != "codebase":
            return resolved
        details = resolved.binding.details
        bound = replace(
            details,
            mandatory_filters=(
                *details.mandatory_filters,
                MetadataFilter("repository", self.repository),
            ),
        )
        return SimpleNamespace(binding=SimpleNamespace(details=bound))


@pytest.fixture
def repository_bound(fused):
    """The fused world, whose codebase source may read the ``travel-api`` repository only."""
    original = fused.knowledge.bindings
    fused.knowledge.bindings = RepositoryBound(original, "travel-api")
    yield fused
    fused.knowledge.bindings = original


def outside_repository(count: int, words: int) -> list[tuple]:
    """Rows of the same initiative and source that the repository-bound binding excludes.

    They repeat the question's terms, so they change every stored statistic of the source: the
    chunk count, the average length and the document frequency of each term.
    """
    rows = []
    for number in range(count):
        text = " ".join(["seat hold expired SeatHoldExpired BKG-4091 confirmation code"] * words)
        chunk = Chunk(f"fleet-{number}", "codebase", f"fleet/tool_{number}.py", 0, text)
        values = list(row(chunk, ingestion="fleet"))
        values[3] = "fleet-tools"  # repository
        rows.append(tuple(values))
    return rows


def insert(database, rows) -> None:
    connection = database.connect()
    try:
        cursor = connection.cursor()
        for values in rows:
            cursor.execute(INSERT, values)
    finally:
        connection.close()


BOUND_QUESTIONS = ("seat hold expired BKG-4091", "confirmation code", "SeatHoldExpired")


def test_chunks_a_repository_filtered_binding_excludes_never_move_its_bm25_scores(
    repository_bound, database
):
    world, search = repository_bound, repository_bound.knowledge.search

    def scores(question):
        (_, bound) = physical(world, question, ("codebase",))[0]
        assert ("repository", "travel-api") in bound.required_filters
        (hits,) = search.lexical([bound])
        assert hits and all(hit.metadata.repository == "travel-api" for hit in hits)
        return [(key_of(hit), hit.score) for hit in hits]

    def whole_source(question):
        original, world.knowledge.bindings = (
            world.knowledge.bindings,
            world.knowledge.bindings.inner,
        )
        try:
            (_, query) = physical(world, question, ("codebase",))[0]
        finally:
            world.knowledge.bindings = original
        (hits,) = search.lexical([query])
        return [
            (key_of(hit), hit.score) for hit in hits if hit.metadata.repository != "fleet-tools"
        ]

    def stored():
        return database.run(
            "SELECT chunk_count, total_length FROM knowledge.chunks_lexical_corpus "
            "WHERE initiative_id = %s AND knowledge_source_id = 'codebase'",
            (INITIATIVE,),
        )[0]

    def returned(question):
        chunks = world.retrieve(question, sources=("codebase",), top_k=20)
        assert all(chunk.metadata.repository == "travel-api" for chunk in chunks)
        return [(key_of(chunk), chunk.score) for chunk in chunks]

    before = {question: scores(question) for question in BOUND_QUESTIONS}
    before_returned = {question: returned(question) for question in BOUND_QUESTIONS}
    unfiltered = {question: whole_source(question) for question in BOUND_QUESTIONS}
    statistics = stored()
    # With nothing excluded yet, the filtered corpus is the whole source: computing the
    # statistics in the statement gives the scores the stored statistics give.
    for question in BOUND_QUESTIONS:
        assert [key for key, _ in before[question]] == [key for key, _ in unfiltered[question]]
        assert [score for _, score in before[question]] == pytest.approx(
            [score for _, score in unfiltered[question]], rel=1e-9
        )

    # Many short excluded chunks, then a few very long ones: a different count and a different
    # average length each time.
    for count, words in ((40, 1), (5, 60)):
        insert(database, outside_repository(count, words))
        try:
            changed = stored()
            assert changed[0] == statistics[0] + count and changed[1] > statistics[1]
            for question in BOUND_QUESTIONS:
                # Same eligible chunks, same order, same scores to the last bit.
                assert scores(question) == before[question], (count, words, question)
                assert returned(question) == before_returned[question]
                # The test can tell: a binding that allows the whole source does see them move.
                moved = whole_source(question)
                assert [score for _, score in moved] != [score for _, score in unfiltered[question]]
        finally:
            database.run("DELETE FROM knowledge.chunks WHERE ingestion_id = 'fleet'")
    assert stored() == statistics

    # The statistics of the whole source were never read for the bound binding.
    world.reset()
    world.retrieve(BOUND_QUESTIONS[0], sources=("codebase",))
    lexical = [sql for sql in world.statements if "lexical_terms" in sql]
    assert len(lexical) == 1 and "chunks_lexical_" not in lexical[0]
    assert lexical[0].count('d."repository" = %s') == 2  # the corpus and the candidates
    assert world.traces.last.degraded == []


def test_a_caller_filter_narrows_a_bound_binding_s_results_but_not_its_statistics(
    repository_bound,
):
    world, search = repository_bound, repository_bound.knowledge.search
    (_, bound) = physical(world, "src payments booking confirmation", ("codebase",))[0]
    (everything,) = search.lexical([bound])
    narrowed = replace(bound, caller_filters=(("path_prefix", "src/booking/"),))
    (some,) = search.lexical([narrowed])
    assert 0 < len(some) < len(everything)
    assert all(hit.metadata.path.startswith("src/booking/") for hit in some)
    full = {key_of(hit): hit.score for hit in everything}
    assert {key_of(hit): hit.score for hit in some} == {
        key: score for key, score in full.items() if BY_KEY[key].path.startswith("src/booking/")
    }


def test_a_bound_scope_that_cannot_be_scored_in_time_loses_only_its_lexical_candidates(
    repository_bound,
):
    """The database cancels the filtered statement at its timeout (a real ``57014``)."""
    world = repository_bound
    search = world.knowledge.search
    connect, timeout = search._connect, search._lexical_timeout

    def slow(secret):
        connection = connect(secret)
        cursor_of = connection.cursor

        class Slow:
            def cursor(self):
                cursor = cursor_of()
                execute = cursor.execute

                def delayed(sql, parameters=()):
                    if "postings AS MATERIALIZED" in sql:  # only the filtered statement
                        return execute("SELECT pg_sleep(5)")
                    return execute(sql, parameters)

                cursor.execute = delayed
                return cursor

            def __getattr__(self, name):
                return getattr(connection, name)

        return Slow()

    search._connect, search._lexical_timeout = slow, 150
    try:
        world.reset()
        started = time.monotonic()
        chunks = world.retrieve("which background task frees unpaid places BKG-4091", top_k=10)
        elapsed = time.monotonic() - started
    finally:
        search._connect, search._lexical_timeout = connect, timeout
    trace = world.traces.last
    assert trace.degraded == ["lexical_scope_timeout"] and trace.outcome == "degraded"
    assert elapsed < 3
    sources = {chunk.knowledge_source_id for chunk in chunks}
    assert sources == {"architecture", "codebase"}  # semantic still answers for both sources
    # The other source keeps its lexical candidates: the error code is found by BM25 alone.
    assert "error-catalogue" in [key_of(chunk) for chunk in chunks]
    assert trace.candidates["lexical"] >= 1
    # No statement read the whole source's statistics for the bound scope afterwards.
    assert not [
        sql
        for sql in world.statements
        if "chunks_lexical_terms" in sql and '"repository" = %s' in sql
    ]


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
def test_a_row_outside_the_required_filters_voids_the_request_before_the_reranker(
    reranked, database, leg
):
    """If a statement ever lost its filter, nothing is returned and nothing is reranked."""
    search = reranked.knowledge.search
    original = getattr(search, leg)
    foreign = stored(database, BY_KEY["other-doc"])

    def leaking(queries, **options):
        found = original(queries, **options)
        hit = found[0][0].model_copy(
            update={"metadata": found[0][0].metadata.model_copy(update={"initiative_id": OTHER})}
        )
        assert foreign["initiative_id"] == OTHER
        return [[hit, *found[0]], *found[1:]]

    setattr(search, leg, leaking)
    try:
        with pytest.raises(KnowledgeError) as refused:
            reranked.retrieve("the seat hold expired")
    finally:
        delattr(search, leg)
    assert refused.value.code == "knowledge_isolation_violation"
    assert reranked.rerank.calls == []
    assert reranked.traces.last.error_code == "knowledge_isolation_violation"


@pytest.mark.parametrize(
    ("request_changes", "principal", "code"),
    [
        ({}, Principal("mallory", "oidc"), "authorization_failed"),
        ({"initiative_id": OTHER}, DANA, "authorization_failed"),
        ({"sources": ("architecture", "payroll")}, DANA, "knowledge_source_not_found"),
    ],
    ids=["not-a-member", "another-initiative", "one-unknown-source"],
)
def test_an_unauthorized_request_fails_closed_before_any_search_or_model_call(
    reranked, request_changes, principal, code
):
    with pytest.raises(KnowledgeError) as refused:
        reranked.retrieve("BKG-4091", principal=principal, **request_changes)
    assert refused.value.code == code
    assert reranked.bedrock.embeddings == [] and reranked.rerank.calls == []
    assert reranked.statements == []


def test_caller_filters_narrow_both_legs_and_cannot_widen_them(fused):
    chunks = fused.retrieve("BKG-4091 seat hold", top_k=10, filters={"path_prefix": "src/booking/"})
    assert chunks and all(chunk.metadata.path.startswith("src/booking/") for chunk in chunks)
    assert all(chunk.metadata.initiative_id == INITIATIVE for chunk in chunks)
    for hostile in ("'; DROP TABLE knowledge.chunks; --", "%' OR '1'='1", "(a|b)*{9} \\ [x"):
        fused.retrieve(hostile, top_k=3)
        fused.retrieve("hold", filters={"path_prefix": hostile}, top_k=3)
    assert not fused.traces.last.degraded
    assert fused.database.run("SELECT count(*) FROM knowledge.chunks")[0][0] == len(CORPUS)


# -- a leg is unavailable ------------------------------------------------------------------------


def test_without_the_embedding_model_the_lexical_candidates_are_returned(reranked):
    reranked.bedrock.fail_embedding = RuntimeError("ModelTimeoutException")
    assert set(reranked.keys("BKG-4091", top_k=2)) == {"error-catalogue", "holds-module"}
    trace = reranked.traces.last
    assert trace.degraded == ["semantic_unavailable"] and trace.outcome == "degraded"
    assert "semantic" not in trace.candidates and trace.candidates["lexical"] >= 2


def test_without_the_lexical_structures_the_semantic_candidates_are_returned(
    database, tmp_path_factory, worlds
):
    """A relation the lexical migration has not reached: hybrid degrades, semantic is intact."""
    world = worlds["fused"]
    world.reset()
    search = world.knowledge.search
    original = search.lexical

    def missing(queries, **options):
        return original([_renamed(query) for query in queries], **options)

    search.lexical = missing
    try:
        question = "which background task frees unpaid places"
        assert world.keys(question, top_k=1) == ["hold-sweeper"]
        trace = world.traces.last
        assert trace.degraded == ["lexical_unavailable"] and "lexical" not in trace.candidates
        world.bedrock.fail_embedding = RuntimeError("down")
        with pytest.raises(KnowledgeError) as refused:
            world.retrieve(question)
        assert refused.value.code == "knowledge_unavailable"
        assert world.traces.last.error_code == "knowledge_unavailable"
    finally:
        del search.lexical


def _renamed(query):
    from dataclasses import replace

    return replace(query, table="chunks_without_lexical")


# -- the semantic-only path is what it was ---------------------------------------------------------


def test_semantic_mode_is_one_vector_statement_per_source_and_nothing_else(semantic, database):
    question = "which background task frees unpaid places"
    chunks = semantic.retrieve(question, top_k=4)
    assert semantic.knowledge.hybrid is None
    assert key_of(chunks[0]) == "hold-sweeper"
    assert [chunk.score for chunk in chunks] == sorted((c.score for c in chunks), reverse=True)
    assert all(-1.0 <= chunk.score <= 1.0 for chunk in chunks)  # cosine similarity, as before
    searches = [sql for sql in semantic.statements if "FROM" in sql]
    assert len(searches) == 2 and all("<=>" in sql for sql in searches)
    assert not any("lexical" in sql for sql in semantic.statements)
    trace = semantic.traces.last
    assert trace.mode == "semantic" and trace.outcome == "ok" and not trace.reranked
    assert set(trace.candidates) == {"semantic", "returned"}


# -- the agent's tool, and what is recorded --------------------------------------------------------


def test_the_knowledge_search_tool_returns_hybrid_results_with_citations(reranked):
    trusted = reranked.staging.platform.contexts.resolve(
        AuthenticatedRuntimeSelection(DANA, INITIATIVE, ENVIRONMENT, uuid4().hex)
    )
    context = create_agent_context(
        authorization=trusted.resolution.authorization,
        task_id="task-1",
        request_id="req-1",
        correlation_id="corr-1",
        trace_id="trace-1",
        session_id="sess-1",
    )
    result = asyncio.run(
        KnowledgeToolProvider(reranked.knowledge).invoke_tool(
            "knowledge_search",
            Invocation(input={"source": "codebase", "query": "BKG-4091", "top_k": 3}),
            context=context,
        )
    )
    assert result.status.value == "succeeded"
    first = result.output["chunks"][0]
    assert first["path"] == "src/booking/holds.py" and first["repository"] == "travel-api"
    assert first["revision"] == "v1" and first["source_class"] == "code"
    assert "BKG-4091" in first["text"]


def test_telemetry_records_counts_models_and_reasons_but_no_question_or_chunk(
    reranked, caplog, monkeypatch
):
    question = "why did the reservation fail with BKG-4091"
    metrics = []

    class Collector:
        def emit(self, point):
            metrics.append((point.name, point.value, tuple(sorted(point.labels.items()))))

    recorder = reranked.knowledge.observers[0].metrics
    monkeypatch.setattr(recorder, "sinks", (*recorder.sinks, Collector()))
    reranked.rerank.reply = RuntimeError("AccessDeniedException: " + question)
    with caplog.at_level(logging.INFO, logger="ai_dlc.knowledge"):
        chunks = reranked.retrieve(question, top_k=3)
    (record,) = [r for r in caplog.records if r.name == "ai_dlc.knowledge"]
    line = json.loads(record.getMessage())
    assert line["kind"] == "knowledge.retrieval" and line["initiative_id"] == INITIATIVE
    assert line["mode"] == "hybrid_rerank" and line["outcome"] == "degraded"
    assert line["degraded"] == ["rerank_unavailable"] and line["reranked"] is False
    assert line["embedding_profile"] == PROFILE and line["embedding_model"] == EMBED_MODEL
    assert line["rerank_model"] == "cohere.rerank-v3-5:0"
    assert set(line["candidates"]) == {"semantic", "lexical", "fused", "rerank_input", "returned"}
    assert line["candidates"]["returned"] == 3
    assert {"semantic", "lexical", "fuse", "rerank", "total"} <= set(line["duration_ms"])
    assert record.levelno == logging.WARNING
    names = {name for name, _, _ in metrics}
    assert names == {
        "knowledge.retrievals",
        "knowledge.retrieval.stage.duration_ms",
        "knowledge.retrieval.candidates",
        "knowledge.retrieval.degraded",
    }
    labels = {(name, labels) for name, _, labels in metrics}
    assert (
        "knowledge.retrievals",
        (("failure_domain", "none"), ("initiative", INITIATIVE), ("mode", "hybrid_rerank"),
         ("outcome", "degraded")),
    ) in labels  # fmt: skip
    assert (
        "knowledge.retrieval.degraded",
        (("initiative", INITIATIVE), ("reason", "rerank_unavailable")),
    ) in labels
    assert (
        "knowledge.retrieval.candidates",
        3.0,
        (("initiative", INITIATIVE), ("stage", "returned")),
    ) in metrics
    everything = record.getMessage() + json.dumps([str(item) for item in metrics])
    for secret in (question, "BKG-4091", "reservation", chunks[0].text[:20], "AccessDenied"):
        assert secret not in everything
    assert reranked.database.reader_password not in everything


# -- a small labeled evaluation -------------------------------------------------------------------
#
# Ten questions over the Travel Platform corpus (fourteen chunks and two rows of another
# initiative): four exact identifiers, four paraphrases, two that mix both. BM25 is the real
# SQL. The embedding and the reranker are doubles, so the "semantic", "fused" and "reranked"
# rows show how the pipeline combines its stages, not how good the Cohere models are.
# docs/operations/hybrid-retrieval.md says how to measure that in dev.

EVALUATION = {
    # mode: MRR and Recall@3 over all ten questions, then MRR by kind of question
    "semantic": {"mrr": 0.64, "recall@3": 0.55, "exact": 0.21, "paraphrase": 1.0, "mixed": 0.75},
    "bm25": {"mrr": 0.62, "recall@3": 0.6, "exact": 1.0, "paraphrase": 0.06, "mixed": 1.0},
    "fused": {"mrr": 0.93, "recall@3": 1.0, "exact": 1.0, "paraphrase": 0.83, "mixed": 1.0},
    "reranked": {"mrr": 1.0, "recall@3": 1.0, "exact": 1.0, "paraphrase": 1.0, "mixed": 1.0},
}


def rankings(worlds, question) -> dict[str, list[str]]:
    for world in worlds.values():
        world.reset()
    return {
        "semantic": worlds["semantic"].keys(question.text, top_k=5),
        "bm25": lexical_keys(worlds["fused"], question.text)[:5],
        "fused": worlds["fused"].keys(question.text, top_k=5),
        "reranked": worlds["reranked"].keys(question.text, top_k=5),
    }


def reciprocal_rank(keys, relevant) -> float:
    return next((1 / place for place, key in enumerate(keys, 1) if key in relevant), 0.0)


def mean(values) -> float:
    values = list(values)
    return round(sum(values) / len(values), 2)


def evaluate(worlds) -> dict[str, dict[str, float]]:
    found = {question: rankings(worlds, question) for question in QUESTIONS}
    table = {}
    for mode in EVALUATION:
        table[mode] = {
            "mrr": mean(reciprocal_rank(found[q][mode], q.relevant) for q in QUESTIONS),
            "recall@3": mean(
                len(set(found[q][mode][:3]) & q.relevant) / len(q.relevant) for q in QUESTIONS
            ),
        }
        for kind in ("exact", "paraphrase", "mixed"):
            table[mode][kind] = mean(
                reciprocal_rank(found[q][mode], q.relevant) for q in QUESTIONS if q.kind == kind
            )
    return table


def test_labeled_evaluation_of_each_retrieval_mode(worlds):
    table = evaluate(worlds)
    print("\nEVALUATION " + json.dumps(table))
    assert table == EVALUATION
    # Each leg is strong where the other is blind,
    assert table["bm25"]["exact"] == 1.0 > table["semantic"]["exact"]
    assert table["semantic"]["paraphrase"] == 1.0 > table["bm25"]["paraphrase"]
    # fusion keeps every relevant chunk within reach on every kind of question,
    assert table["fused"]["recall@3"] > max(
        table["semantic"]["recall@3"], table["bm25"]["recall@3"]
    )
    assert table["fused"]["mrr"] > max(table["semantic"]["mrr"], table["bm25"]["mrr"])
    # and reranking only reorders what fusion found (a behaviour check: the reranker is a double).
    assert table["reranked"]["mrr"] >= table["fused"]["mrr"]
    assert table["reranked"]["recall@3"] >= table["fused"]["recall@3"]


MODE_NAMES = {
    "semantic": "Semantic only",
    "bm25": "BM25 only",
    "fused": "Fused (RRF)",
    "reranked": "Fused and reranked",
}


def test_the_evaluation_in_the_runbook_is_the_one_this_test_computes():
    runbook = (ROOT / "docs/operations/hybrid-retrieval.md").read_text()
    for mode, scores in EVALUATION.items():
        cells = " | ".join(
            f"{scores[name]:.2f}" for name in ("mrr", "recall@3", "exact", "paraphrase", "mixed")
        )
        assert f"| {MODE_NAMES[mode]} | {cells} |" in runbook, mode


# -- the migration ---------------------------------------------------------------------------------

STATISTICS = (
    "SELECT initiative_id, knowledge_source_id, embedding_profile, chunk_count, total_length "
    "FROM knowledge.chunks_lexical_corpus WHERE chunk_count > 0 ORDER BY 1, 2, 3",
    "SELECT initiative_id, knowledge_source_id, embedding_profile, term, document_frequency "
    "FROM knowledge.chunks_lexical_terms WHERE document_frequency > 0 ORDER BY 1, 2, 3, 4",
)


def statistics(database):
    return [database.run(sql) for sql in STATISTICS]


@pytest.fixture
def scratch():
    """A second database on the same server, so migration tests never disturb the corpus."""
    admin = Database()
    name = f"lexical_{uuid4().hex[:8]}"
    admin.run(f"CREATE DATABASE {name}")
    database = Database()
    database.name = name
    yield database
    admin.run(f"DROP DATABASE {name} WITH (FORCE)")


def test_the_migration_is_additive_and_the_backfill_brings_existing_chunks_in(scratch):
    scratch.apply("knowledge.sql")
    load(scratch)
    identity = "SELECT oid, relfilenode FROM pg_class WHERE oid = 'knowledge.chunks'::regclass"
    rows = "SELECT chunk_id, content, embedding::text, ingested_at FROM knowledge.chunks ORDER BY 1"
    before_identity, before_rows = scratch.run(identity), scratch.run(rows)

    scratch.apply("knowledge-lexical.sql")
    scratch.apply("knowledge-lexical.sql")  # safe to run again
    # Same table, same file on disk, same rows: nothing was rewritten or rebuilt.
    assert scratch.run(identity) == before_identity and scratch.run(rows) == before_rows
    assert scratch.run("SELECT count(*) FROM knowledge.chunks WHERE lexical_tf IS NOT NULL") == [
        [0]
    ]
    assert statistics(scratch) == [[], []]  # not in the lexical corpus until backfilled

    batches = []
    while (changed := scratch.run("SELECT knowledge.lexical_backfill(5)")[0][0]) > 0:
        batches.append(changed)
    assert sum(batches) == len(CORPUS) and max(batches) == 5
    assert scratch.run("SELECT count(*) FROM knowledge.chunks WHERE lexical_tf IS NULL") == [[0]]
    assert [row[1:] for row in scratch.run(rows)] == [row[1:] for row in before_rows]
    incremental = statistics(scratch)
    scratch.run("SELECT knowledge.lexical_refresh_statistics()")
    assert statistics(scratch) == incremental and incremental[0]


def test_statistics_follow_every_insert_replacement_and_delete(scratch):
    """What ingestion does to a document revision, and what an operator might do by hand."""
    scratch.reset("knowledge.sql", "knowledge-lexical.sql")
    load(scratch)
    replacement = Chunk("hold-window", "architecture", "booking-confirmation.md", 0,
                        "A seat is now held for 20 minutes. Lapsed holds raise BKG-4091.",
                        revision="v2")  # fmt: skip
    connection = scratch.connect()
    connection.autocommit = False
    cursor = connection.cursor()
    # One transaction, as the ingestion writer does it: the old revision out, the new one in.
    cursor.execute(
        "DELETE FROM knowledge.chunks WHERE document_id = 'booking-confirmation.md' "
        "AND initiative_id = %s",
        (INITIATIVE,),
    )
    cursor.execute(INSERT, row(replacement, ingestion="seed-2"))
    connection.commit()
    connection.close()
    scratch.run(
        "UPDATE knowledge.chunks SET content = content || ' Zeppelin.' WHERE path = 'refunds.md'"
    )
    scratch.run("UPDATE knowledge.chunks SET knowledge_source_id = 'codebase', "
                "source_class = 'other' WHERE path = 'loyalty.md'")  # fmt: skip
    scratch.run(
        "DELETE FROM knowledge.chunks WHERE initiative_id = %s AND path = 'errors.md'", (OTHER,)
    )
    incremental = statistics(scratch)
    terms = {(row[0], row[1], row[3]): row[4] for row in incremental[1]}
    assert terms[(INITIATIVE, "architecture", "zeppelin")] == 1
    assert (INITIATIVE, "architecture", "hold-sweeper") not in terms  # its only chunk is gone
    assert (INITIATIVE, "codebase", "loyalty") in terms
    assert scratch.run(
        "SELECT count(*) FROM knowledge.chunks_lexical_terms WHERE document_frequency <= 0"
    ) == [[0]]
    scratch.run("SELECT knowledge.lexical_refresh_statistics()")
    assert statistics(scratch) == incremental
    scratch.run("TRUNCATE knowledge.chunks")
    assert statistics(scratch) == [[], []]


def test_concurrent_writers_of_one_source_leave_exact_statistics(scratch):
    from concurrent.futures import ThreadPoolExecutor

    scratch.reset("knowledge.sql", "knowledge-lexical.sql")

    def write(worker: int) -> None:
        connection = scratch.connect()
        connection.autocommit = False
        cursor = connection.cursor()
        for round_ in range(6):
            words = " ".join(f"term{(worker + round_ + n) % 9}" for n in range(5))
            chunk = Chunk("w", "architecture", f"w{worker}.md", round_, f"shared {words}")
            cursor.execute(INSERT, row(chunk, ingestion=f"w{worker}"))
            if round_ % 2:
                cursor.execute(
                    "DELETE FROM knowledge.chunks WHERE ingestion_id = %s AND chunk_index = %s",
                    (f"w{worker}", round_ - 1),
                )
            connection.commit()
        connection.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(8)))
    incremental = statistics(scratch)
    # 48 inserts and 24 deletes across eight interleaved writers; each chunk has nine terms.
    assert incremental[0] == [[INITIATIVE, "architecture", PROFILE, 24, 24 * 9]]
    assert dict((row[3], row[4]) for row in incremental[1])["shared"] == 24
    scratch.run("SELECT knowledge.lexical_refresh_statistics()")
    assert statistics(scratch) == incremental


def test_the_reader_role_ranks_with_the_statistics_and_can_change_nothing(database):
    import pg8000.dbapi

    assert database.run("SELECT count(*) FROM knowledge.chunks_lexical_terms", user="aidlc_reader")
    for statement in (
        "UPDATE knowledge.chunks_lexical_corpus SET chunk_count = 0",
        "DELETE FROM knowledge.chunks_lexical_terms",
        "INSERT INTO knowledge.chunks_lexical_terms VALUES ('a', 'b', 'c', 'd', 1)",
        "UPDATE knowledge.chunks SET lexical_length = 0",
        "SELECT knowledge.lexical_backfill(1)",
        "SELECT knowledge.lexical_refresh_statistics()",
        "DROP INDEX knowledge.chunks_lexical",
    ):
        with pytest.raises(pg8000.dbapi.DatabaseError):
            database.run(statement, user="aidlc_reader")


BACKFILL = """
source "$SCRIPT"
number() { "$PYTHON" "$HELPER" "$1"; }
sleep() {
  echo "$1" >> "$WAITS"
  if [ -n "${GO:-}" ]; then while [ ! -e "$GO" ]; do command sleep 0.05; done; fi
}
lexical_backfill number
echo "CREDENTIALS WOULD BE ROTATED NOW"
"""
HELPER = """
import sys
from support.postgres import Database
database = Database()
database.name = sys.argv[1]
print(database.run(sys.argv[2])[0][0])
"""


def backfill_process(scratch, tmp_path, **environment):
    """The deploy script's own backfill loop, with SQL sent to the scratch database."""
    helper = tmp_path / "number.py"
    helper.write_text(HELPER)
    wrapper = tmp_path / "number.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper}" "{scratch.name}" "$1"\n')
    wrapper.chmod(0o700)
    return subprocess.Popen(
        ["bash", "-c", BACKFILL.replace('"$PYTHON" "$HELPER"', f'"{wrapper}"')],
        env={
            **os.environ,
            "SCRIPT": str(ROOT / "scripts/deploy/platform.sh"),
            "WAITS": str(tmp_path / "waits"),
            "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests")]),
            **environment,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def holding(scratch, where="TRUE"):
    """A transaction that keeps pending chunks locked, as an ingestion replacing them would."""
    connection = scratch.connect()
    connection.autocommit = False
    cursor = connection.cursor()
    cursor.execute(f"SELECT chunk_id FROM knowledge.chunks WHERE {where} FOR UPDATE")
    return connection, len(cursor.fetchall())


PENDING = "SELECT count(*) FROM knowledge.chunks WHERE lexical_tf IS NULL"


def test_a_backfill_whose_pending_rows_stay_locked_fails_before_any_credential_changes(
    scratch, tmp_path
):
    scratch.apply("knowledge.sql")
    load(scratch)
    scratch.apply("knowledge-lexical.sql")
    holder, locked = holding(scratch)
    try:
        assert locked == len(CORPUS) == scratch.run(PENDING)[0][0]
        # The condition itself: a batch that changes nothing while every row is still pending.
        assert scratch.run("SELECT knowledge.lexical_backfill(500)") == [[0]]
        process = backfill_process(scratch, tmp_path, AIDLC_BACKFILL_ATTEMPTS="3")
        out, err = process.communicate(timeout=120)
    finally:
        holder.rollback()
        holder.close()
    assert process.returncode == 1
    assert f"incomplete: {locked} chunks are still pending" in err
    assert "No credential was changed" in err and "Run this command again" in err
    assert "CREDENTIALS WOULD BE ROTATED NOW" not in out and "complete" not in out
    # Bounded, growing waits between the three attempts; none after the last.
    assert (tmp_path / "waits").read_text().split() == ["2", "4"]
    assert scratch.run(PENDING) == [[locked]]


def test_a_backfill_waits_for_locked_rows_and_completes_when_they_are_released(scratch, tmp_path):
    scratch.apply("knowledge.sql")
    load(scratch)
    scratch.apply("knowledge-lexical.sql")
    holder, locked = holding(scratch, "knowledge_source_id = 'codebase'")
    waits, go = tmp_path / "waits", tmp_path / "go"
    process = backfill_process(scratch, tmp_path, GO=str(go))
    try:
        # The free rows are backfilled; then a batch changes nothing and the loop backs off.
        deadline = time.monotonic() + 60
        while not waits.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert waits.exists() and process.poll() is None
        assert scratch.run(PENDING) == [[locked]] and 0 < locked < len(CORPUS)
    finally:
        holder.commit()  # the other transaction finishes
        holder.close()
        go.touch()
    out, err = process.communicate(timeout=120)
    assert process.returncode == 0, err
    assert f"{locked} chunks pending but locked by another transaction; retrying in 2s" in err
    assert f"Lexical backfill complete: {len(CORPUS)} chunks updated, 0 pending." in out
    assert out.strip().endswith("CREDENTIALS WOULD BE ROTATED NOW")
    assert scratch.run(PENDING) == [[0]]
    counted = scratch.run("SELECT sum(chunk_count) FROM knowledge.chunks_lexical_corpus")
    assert counted == [[len(CORPUS)]]


def test_the_documented_rollback_removes_every_lexical_object_and_keeps_the_chunks(scratch):
    scratch.reset("knowledge.sql", "knowledge-lexical.sql")
    load(scratch)
    rows = "SELECT chunk_id, content, embedding::text FROM knowledge.chunks ORDER BY 1"
    before = scratch.run(rows)
    runbook = (ROOT / "docs/operations/hybrid-retrieval.md").read_text()
    block = runbook.split("<!-- rollback-sql -->")[1].split("```sql\n")[1].split("```")[0]
    for statement in (part.strip() for part in block.split(";")):
        if statement:
            scratch.run(statement)
    assert scratch.run(rows) == before
    left = scratch.run(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'knowledge' AND c.relname LIKE '%lexical%'"
    ) + scratch.run(
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'knowledge' AND p.proname LIKE '%lexical%'"
    ) + scratch.run(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'knowledge' "
        "AND column_name LIKE 'lexical%'"
    )  # fmt: skip
    assert left == [[0], [0], [0]]
    scratch.run(INSERT, row(Chunk("again", "architecture", "again.md", 0, "still writable")))
    scratch.apply("knowledge-lexical.sql")  # and it can be applied again afterwards
