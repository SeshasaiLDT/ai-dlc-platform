"""Hybrid retrieval without a database: fusion, bounds, reranker validation and fallbacks.

The stores and the reranker here are in-memory doubles, so these checks run everywhere. What the
SQL does, and the whole path as deployed, is in ``tests/test_hybrid_retrieval_postgres.py``.
"""

import json
import threading
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from ai_dlc.adapters.knowledge.pgvector import build_lexical_statement, build_statement
from ai_dlc.adapters.knowledge.rerank import BedrockReranker, parse_results
from ai_dlc.application.knowledge import Hit, KnowledgeError, RetrievalRequest
from ai_dlc.application.knowledge.hybrid import (
    Candidate,
    HybridRetriever,
    HybridSettings,
    LegsUnavailable,
    RerankFailure,
    RetrievalTrace,
    chunk_identity,
    ranked,
    reciprocal_rank_fusion,
    shortlist,
    validated_ranking,
)
from ai_dlc.application.knowledge.service import KnowledgeService, PhysicalQuery
from ai_dlc.application.resource_bindings.models import KnowledgeIsolation
from ai_dlc.deployment.config import DeploymentConfigError, load_config

INITIATIVE = "travel-platform"
ARN = "arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0"


def hit(name, score=0.5, *, source="architecture", initiative=INITIATIVE, text=None, **changes):
    metadata = {
        "initiative_id": initiative,
        "knowledge_source_id": source,
        "source_class": "design_document",
        "document_id": f"{name}.md",
        "path": f"{name}.md",
        "revision": "v1",
        "content_sha256": "a" * 64,
        "chunk_index": 0,
        "ingestion_id": "ing-1",
        "ingested_at": datetime(2026, 12, 1, tzinfo=UTC),
        "embedding_profile": "cohere-embed-v4-1024",
        **changes,
    }
    return Hit(text=text or f"text of {name}", score=score, metadata=metadata)


def query(source="architecture", top_k=5, text="question"):
    return PhysicalQuery(
        connection_alias="shared-vector",
        table="chunks",
        namespace="knowledge",
        isolation=KnowledgeIsolation.FILTERED_SHARED_LOCATION,
        required_filters=(("initiative_id", INITIATIVE), ("knowledge_source_id", source)),
        caller_filters=(),
        query=text,
        top_k=top_k,
    )


class Store:
    """Both legs, scripted per source. Records the queries it was given."""

    def __init__(self, semantic=None, lexical=None):
        self.results = {"semantic": semantic or {}, "lexical": lexical or {}}
        self.seen = {"semantic": [], "lexical": []}
        self.fail: dict[str, Exception] = {}
        self.wait: dict[str, threading.Event] = {}

    def _leg(self, leg, queries):
        self.seen[leg].append(list(queries))
        if leg in self.wait:
            self.wait[leg].wait(5)
        if leg in self.fail:
            raise self.fail[leg]
        return [
            list(self.results[leg].get(dict(q.required_filters)["knowledge_source_id"], []))
            for q in queries
        ]

    def semantic(self, queries):
        return self._leg("semantic", queries)

    def lexical(self, queries):
        return self._leg("lexical", queries)


class Scripted:
    model = "cohere.rerank-v3-5:0"

    def __init__(self, answer=None):
        self.answer, self.calls = answer, []

    def rerank(self, question, documents):
        self.calls.append((question, list(documents)))
        if isinstance(self.answer, Exception):
            raise self.answer
        if callable(self.answer):
            return self.answer(documents)
        return [(index, 1.0 - index / 100) for index in range(len(documents))]


def run(store, reranker=None, *, sources=("architecture",), top_k=5, settings=None, **changes):
    retriever = HybridRetriever(store, reranker, settings or HybridSettings(**changes))
    request = RetrievalRequest(
        initiative_id=INITIATIVE, sources=sources, query="question", top_k=top_k
    )
    trace = RetrievalTrace(initiative_id=INITIATIVE, mode=retriever.mode)
    chunks = retriever.retrieve(
        request,
        [(source, query(source)) for source in sources],
        check=KnowledgeService._checked,
        trace=trace,
    )
    return chunks, trace


def names(chunks):
    return [chunk.metadata.path.removesuffix(".md") for chunk in chunks]


# -- fusion ------------------------------------------------------------------------------------


def test_reciprocal_rank_fusion_sums_one_over_k_plus_rank_across_legs():
    semantic = {"architecture": [hit("a", 0.9), hit("b", 0.8), hit("c", 0.7)]}
    lexical = {"architecture": [hit("c", 12.0), hit("a", 3.0), hit("d", 1.0)]}
    chunks, trace = run(Store(semantic, lexical), rrf_k=60)
    assert names(chunks) == ["a", "c", "b", "d"]
    assert [chunk.score for chunk in chunks] == pytest.approx(
        [1 / 61 + 1 / 62, 1 / 63 + 1 / 61, 1 / 62, 1 / 63]
    )
    assert trace.candidates == {"semantic": 3, "lexical": 3, "fused": 4}
    assert not trace.degraded and not trace.reranked


def test_scores_of_the_two_legs_are_never_compared_only_their_ranks():
    semantic = {"architecture": [hit("a", 0.31), hit("b", 0.30)]}
    lexical = {"architecture": [hit("b", 900.0), hit("a", 0.001)]}
    chunks, _ = run(Store(semantic, lexical))
    # Rank 1 and rank 2 in each: an exact tie, whatever the raw scores were.
    assert chunks[0].score == chunks[1].score and names(chunks) == ["a", "b"]


def test_ties_are_broken_by_identity_so_the_order_never_depends_on_arrival():
    one = [hit("m", 0.5), hit("k", 0.5), hit("z", 0.5)]
    forward, _ = run(Store({"architecture": one}, {}))
    backward, _ = run(Store({"architecture": one[::-1]}, {}))
    assert names(forward) == names(backward) == ["k", "m", "z"]
    fused = reciprocal_rank_fusion(
        {
            "lexical": [Candidate(("b",), "s", hit("b"))],
            "semantic": [Candidate(("a",), "s", hit("a"))],
        },
        k=60,
    )
    assert [item.identity for item in fused] == [("a",), ("b",)]
    assert fused[0].ranks == (("semantic", 1),) and fused[1].ranks == (("lexical", 1),)


def test_the_same_chunk_from_both_legs_is_one_candidate():
    same = hit("a", 0.9)
    chunks, trace = run(Store({"architecture": [same]}, {"architecture": [replace_score(same, 7)]}))
    assert names(chunks) == ["a"] and chunks[0].score == pytest.approx(2 / 61)
    assert trace.candidates["fused"] == 1


def replace_score(found, score):
    return found.model_copy(update={"score": score})


@pytest.mark.parametrize(
    "difference",
    [
        {"document_id": "other.md"},
        {"path": "other/a.md"},
        {"revision": "v2"},
        {"chunk_index": 1},
        {"ingestion_id": "ing-2"},
    ],
    ids=lambda change: next(iter(change)),
)
def test_identical_text_with_a_different_identity_is_a_different_chunk(difference):
    first, second = hit("a", text="same words"), hit("a", text="same words", **difference)
    chunks, _ = run(Store({"architecture": [first, second]}, {"architecture": [second, first]}))
    assert len(chunks) == 2 and {chunk.text for chunk in chunks} == {"same words"}


def test_identity_includes_the_source_scope():
    here, there = hit("a", source="architecture"), hit("a", source="codebase")
    assert chunk_identity("architecture", here.metadata) != chunk_identity(
        "codebase", there.metadata
    )
    other = hit("a", initiative="field-operations")
    assert chunk_identity("architecture", here.metadata) != chunk_identity(
        "architecture", other.metadata
    )
    chunks, _ = run(
        Store({"architecture": [here], "codebase": [there]}, {}),
        sources=("architecture", "codebase"),
    )
    assert [chunk.knowledge_source_id for chunk in chunks] == ["architecture", "codebase"]


def test_each_leg_is_one_list_across_sources_and_bounded():
    semantic = {
        "architecture": [hit(f"a{n}", 0.9 - n / 100) for n in range(8)],
        "codebase": [hit(f"c{n}", 0.95 - n / 100, source="codebase") for n in range(8)],
    }
    store = Store(semantic, {})
    chunks, trace = run(store, sources=("architecture", "codebase"), top_k=50, candidates_per_leg=6)
    assert trace.candidates["semantic"] == 6 and len(chunks) == 6
    # By score across sources; c5 and a0 tie at 0.90 and identity puts architecture first.
    assert names(chunks) == ["c0", "c1", "c2", "c3", "c4", "a0"]
    # The limit travels to the store: it never has to return more than the leg may use.
    assert [q.top_k for q in store.seen["semantic"][0]] == [6, 6]
    assert [q.top_k for q in store.seen["lexical"][0]] == [6, 6]
    assert ranked([Candidate(("x",), "s", hit("x"), 1.0)] * 3, 5).__len__() == 1


def test_top_k_is_applied_last():
    semantic = {"architecture": [hit(f"a{n}", 0.9 - n / 100) for n in range(10)]}
    chunks, trace = run(Store(semantic, {}), top_k=3)
    assert names(chunks) == ["a0", "a1", "a2"] and trace.candidates["fused"] == 10


# -- reranking ---------------------------------------------------------------------------------


def fixture_store(count=6):
    return Store({"architecture": [hit(f"a{n}", 0.9 - n / 100) for n in range(count)]}, {})


def test_the_reranker_s_order_replaces_the_fused_order_and_its_scores_are_returned():
    reranker = Scripted(
        lambda documents: [(2, 0.91), (0, 0.5), (1, 0.5), (3, 0.1), (5, 0.0), (4, 0.0)]
    )
    chunks, trace = run(fixture_store(), reranker, top_k=6)
    # Equal relevance keeps the fused order: 0 before 1, 4 before 5.
    assert names(chunks) == ["a2", "a0", "a1", "a3", "a4", "a5"]
    assert [chunk.score for chunk in chunks] == [0.91, 0.5, 0.5, 0.1, 0.0, 0.0]
    assert trace.reranked and trace.rerank_model == "cohere.rerank-v3-5:0"
    assert trace.candidates["rerank_input"] == 6
    (question, documents) = reranker.calls[0]
    assert question == "question"
    assert documents == [f"a{n}.md\n\ntext of a{n}" for n in range(6)]


def test_only_a_bounded_shortlist_is_reranked_and_the_rest_follow_in_fused_order():
    reranker = Scripted(lambda documents: [(i, float(i)) for i in range(len(documents))])
    chunks, trace = run(fixture_store(8), reranker, top_k=8, rerank_candidates=3)
    assert len(reranker.calls[0][1]) == 3 and trace.candidates["rerank_input"] == 3
    assert names(chunks) == ["a2", "a1", "a0", "a3", "a4", "a5", "a6", "a7"]


def test_reranker_input_is_bounded_per_document_and_in_total():
    long = {"architecture": [hit(f"a{n}", 0.9 - n / 100, text="x" * 5000) for n in range(6)]}
    reranker = Scripted()
    run(Store(long, {}), reranker, rerank_document_chars=1000, rerank_input_chars=2500)
    documents = reranker.calls[0][1]
    assert [len(document) for document in documents] == [1000, 1000]
    settings = HybridSettings(rerank_document_chars=200, rerank_input_chars=1000)
    chosen, texts = shortlist(
        [Candidate((n,), "s", hit(f"a{n}", text="y" * 900)) for n in range(9)], settings
    )
    assert len(chosen) == 5 and sum(map(len, texts)) == 1000
    # One document is always sent, even alone over the total; an empty one ends the shortlist.
    assert len(shortlist([Candidate((1,), "s", hit("a", text="z" * 9000))], settings)[0]) == 1
    blank = [Candidate((1,), "s", hit("a")), Candidate((2,), "s", hit("b", text="  ", path=None,
             document_id=None, repository="r")), Candidate((3,), "s", hit("c"))]  # fmt: skip
    assert len(shortlist(blank, settings)[0]) == 1


def test_one_candidate_is_not_worth_a_model_call():
    reranker = Scripted()
    chunks, trace = run(fixture_store(1), reranker)
    assert reranker.calls == [] and names(chunks) == ["a0"] and not trace.degraded


@pytest.mark.parametrize(
    "answer",
    [
        None,
        "ranking",
        [(0, 0.5)],
        [(0, 0.5), (0, 0.4), (1, 0.3)],
        [(0, 0.5), (1, 0.4), (3, 0.3)],
        [(0, 0.5), (1, 0.4), (-1, 0.3)],
        [(0, 0.5), (1, 0.4), (2, float("nan"))],
        [(0, 0.5), (1, 0.4), (2, float("inf"))],
        [(0, 0.5), (1, 0.4), (2, "0.3")],
        [(0, 0.5), (1, 0.4), (2.0, 0.3)],
        [(0, 0.5), (1, 0.4), (True, 0.3)],
        [(0, 0.5), (1, 0.4), (2, 0.3), (1, 0.2)],
        [(0, 0.5, "extra"), (1, 0.4), (2, 0.3)],
    ],
)
def test_an_answer_that_is_not_a_ranking_of_exactly_the_documents_sent_is_refused(answer):
    with pytest.raises(RerankFailure) as refused:
        validated_ranking(answer, 3)
    assert refused.value.code == "rerank_invalid_response"
    chunks, trace = run(fixture_store(3), Scripted(lambda documents: answer))
    assert names(chunks) == ["a0", "a1", "a2"]  # the fused order, untouched
    assert trace.degraded == ["rerank_invalid_response"] and not trace.reranked


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (RuntimeError("boom"), "rerank_unavailable"),
        (RerankFailure("rerank_timeout"), "rerank_timeout"),
        (RerankFailure("something-else"), "rerank_unavailable"),
    ],
)
def test_a_reranker_failure_returns_the_fused_order_and_records_why(failure, reason):
    chunks, trace = run(fixture_store(4), Scripted(failure))
    assert names(chunks) == ["a0", "a1", "a2", "a3"]
    assert trace.degraded == [reason] and trace.outcome == "degraded"
    assert [chunk.score for chunk in chunks] == pytest.approx([1 / (60 + n) for n in range(1, 5)])


def test_a_slow_reranker_is_abandoned_at_its_timeout():
    release = threading.Event()
    reranker = Scripted(lambda documents: release.wait(5) and [])
    chunks, trace = run(fixture_store(4), reranker, rerank_timeout_ms=100, budget_ms=5000)
    release.set()
    assert names(chunks) == ["a0", "a1", "a2", "a3"] and trace.degraded == ["rerank_timeout"]
    assert trace.duration_ms["rerank"] < 1000


def test_no_rerank_call_is_started_once_the_request_budget_is_spent():
    now = [0.0]
    store = fixture_store(4)
    original = store.semantic

    def slow(queries):
        now[0] += 0.49  # the search used all but 10 ms of a 500 ms budget
        return original(queries)

    store.semantic = slow
    reranker = Scripted()
    retriever = HybridRetriever(
        store,
        reranker,
        HybridSettings(budget_ms=500, rerank_timeout_ms=400, lexical_timeout_ms=400),
        clock=lambda: now[0],
    )
    trace = RetrievalTrace(initiative_id=INITIATIVE, mode=retriever.mode)
    request = RetrievalRequest(initiative_id=INITIATIVE, sources=("architecture",), query="q")
    chunks = retriever.retrieve(
        request, [("architecture", query())], check=KnowledgeService._checked, trace=trace
    )
    assert reranker.calls == [] and trace.degraded == ["rerank_skipped_no_budget"]
    assert names(chunks)[:2] == ["a0", "a1"]


# -- a leg is unavailable ----------------------------------------------------------------------


@pytest.mark.parametrize(("failed", "left"), [("semantic", "lexical"), ("lexical", "semantic")])
def test_one_failed_leg_degrades_to_the_other(failed, left):
    store = Store({"architecture": [hit("s", 0.9)]}, {"architecture": [hit("l", 4.0)]})
    store.fail[failed] = RuntimeError("connection reset by peer at 10.0.0.7")
    chunks, trace = run(store)
    assert names(chunks) == [left[0]]
    assert trace.degraded == [f"{failed}_unavailable"] and failed not in trace.candidates
    assert chunks[0].score == pytest.approx(1 / 61)


def test_a_leg_that_overruns_the_budget_is_left_behind():
    store = Store({"architecture": [hit("s", 0.9)]}, {"architecture": [hit("l", 4.0)]})
    store.wait["lexical"] = threading.Event()
    chunks, trace = run(store, budget_ms=500, rerank_timeout_ms=100, lexical_timeout_ms=100)
    store.wait["lexical"].set()
    assert names(chunks) == ["s"] and trace.degraded == ["lexical_timeout"]


def test_with_no_leg_left_the_request_fails_rather_than_returning_nothing():
    store = Store()
    store.fail = {"semantic": RuntimeError("a"), "lexical": RuntimeError("b")}
    with pytest.raises(LegsUnavailable):
        run(store)


def test_a_leg_that_answers_with_the_wrong_shape_is_unavailable_not_trusted():
    store = Store({"architecture": [hit("s", 0.9)]}, {})
    store.lexical = lambda queries: [[], []]  # two lists for one query
    chunks, trace = run(store)
    assert names(chunks) == ["s"] and trace.degraded == ["lexical_unavailable"]


# -- isolation is never degraded ---------------------------------------------------------------


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
@pytest.mark.parametrize(
    "foreign",
    [{"initiative": "field-operations"}, {"source": "payroll"}],
    ids=["another-initiative", "another-source"],
)
def test_a_candidate_outside_the_required_filters_voids_the_request(leg, foreign):
    legs = {"semantic": {"architecture": [hit("a", 0.9)]}, "lexical": {"architecture": [hit("b")]}}
    legs[leg]["architecture"].append(hit("x", 0.1, **foreign))
    reranker = Scripted()
    with pytest.raises(KnowledgeError) as refused:
        run(Store(legs["semantic"], legs["lexical"]), reranker)
    assert refused.value.code == "knowledge_isolation_violation"
    assert reranker.calls == []  # nothing reached the model


def test_the_reranker_only_ever_sees_checked_candidates_of_this_request():
    semantic = {"architecture": [hit("a", 0.9, text="alpha"), hit("b", 0.8, text="beta")]}
    reranker = Scripted()
    run(Store(semantic, {}), reranker)
    assert reranker.calls == [("question", ["a.md\n\nalpha", "b.md\n\nbeta"])]


# -- settings and configuration ----------------------------------------------------------------


def test_defaults_are_thirty_per_leg_twenty_to_the_reranker_and_an_eight_second_budget():
    settings = HybridSettings()
    assert (settings.candidates_per_leg, settings.rerank_candidates, settings.rrf_k) == (30, 20, 60)
    assert (settings.budget_ms, settings.rerank_timeout_ms) == (8000, 3000)
    assert (settings.rerank_document_chars, settings.rerank_input_chars) == (4000, 60_000)
    for bad in (
        {"candidates_per_leg": 0},
        {"candidates_per_leg": 101},
        {"rerank_candidates": 0},
        {"budget_ms": 100},
        {"rerank_timeout_ms": 9000},  # longer than the budget
        {"rerank_input_chars": 10},
        {"unknown": 1},
    ):
        with pytest.raises(ValueError):
            HybridSettings(**bad)


BASE = {
    "AIDLC_DEPLOY_ENVIRONMENT": "dev",
    "AIDLC_DEPLOY_REGION": "us-east-1",
    "AIDLC_DEPLOY_TABLE_NAME": "table",
    "AIDLC_DEPLOY_PAYLOAD_BUCKET": "payloads",
    "AIDLC_DEPLOY_OIDC_ISSUER": "https://issuer.test",
    "AIDLC_DEPLOY_OIDC_JWKS_URI": "https://issuer.test/jwks",
    "AIDLC_DEPLOY_OIDC_AUDIENCES": "client",
    "AIDLC_DEPLOY_SEED_URI": "s3://config/seed.json",
}


def test_existing_deployments_stay_semantic_and_hybrid_is_opt_in():
    config = load_config(BASE)
    assert config.retrieval_mode == "semantic" and config.rerank_model_arn is None
    assert config.retrieval_settings == HybridSettings()
    # What Terraform writes when nothing is configured.
    untouched = load_config(
        BASE
        | {
            "AIDLC_DEPLOY_RETRIEVAL_MODE": "semantic",
            "AIDLC_DEPLOY_RERANK_MODEL_ARN": "",
            "AIDLC_DEPLOY_RETRIEVAL_SETTINGS": "{}",
        }
    )
    assert untouched == config
    hybrid = load_config(
        BASE
        | {
            "AIDLC_DEPLOY_RETRIEVAL_MODE": "hybrid",
            "AIDLC_DEPLOY_RERANK_MODEL_ARN": ARN,
            "AIDLC_DEPLOY_RETRIEVAL_SETTINGS": json.dumps({"candidates_per_leg": 40}),
        }
    )
    assert hybrid.retrieval_mode == "hybrid" and hybrid.rerank_model_arn == ARN
    assert hybrid.retrieval_settings.candidates_per_leg == 40
    assert hybrid.retrieval_settings.rerank_candidates == 20


@pytest.mark.parametrize(
    "changes",
    [
        {"AIDLC_DEPLOY_RETRIEVAL_MODE": "lexical"},
        {"AIDLC_DEPLOY_RERANK_MODEL_ARN": ARN},  # reranking without hybrid retrieval
        {"AIDLC_DEPLOY_RETRIEVAL_MODE": "hybrid", "AIDLC_DEPLOY_RERANK_MODEL_ARN": "cohere.rerank"},
        {"AIDLC_DEPLOY_RETRIEVAL_SETTINGS": "not json"},
        {"AIDLC_DEPLOY_RETRIEVAL_SETTINGS": json.dumps({"candidates_per_leg": 5000})},
        {"AIDLC_DEPLOY_RETRIEVAL_SETTINGS": json.dumps({"surprise": 1})},
    ],
)
def test_invalid_retrieval_configuration_stops_start_up_and_names_only_the_variable(changes):
    with pytest.raises(DeploymentConfigError) as refused:
        load_config(BASE | changes)
    assert "AIDLC_DEPLOY_RE" in str(refused.value)
    assert ARN not in str(refused.value) and "5000" not in str(refused.value)


# -- the Bedrock Rerank adapter ----------------------------------------------------------------


class AgentRuntime:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def rerank(self, **request):
        self.calls.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_the_rerank_request_matches_the_bedrock_agent_runtime_operation():
    """Checked against the SDK's own service model, so a renamed field fails here."""
    botocore = pytest.importorskip("botocore.session")
    from botocore.validate import ParamValidator

    client = AgentRuntime(
        {"results": [{"index": 1, "relevanceScore": 0.83}, {"index": 0, "relevanceScore": 0.11}]}
    )
    reranker = BedrockReranker(client, model_arn=ARN)
    assert reranker.rerank("how long is a seat held?", ["first", "second"]) == [
        (1, 0.83),
        (0, 0.11),
    ]
    (request,) = client.calls
    assert request == {
        "queries": [{"type": "TEXT", "textQuery": {"text": "how long is a seat held?"}}],
        "sources": [
            {
                "type": "INLINE",
                "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": text}},
            }
            for text in ("first", "second")
        ],
        "rerankingConfiguration": {
            "type": "BEDROCK_RERANKING_MODEL",
            "bedrockRerankingConfiguration": {
                "numberOfResults": 2,
                "modelConfiguration": {"modelArn": ARN},
            },
        },
    }
    model = botocore.get_session().get_service_model("bedrock-agent-runtime")
    operation = model.operation_model("Rerank")
    report = ParamValidator().validate(request, operation.input_shape)
    assert not report.has_errors(), report.generate_report()
    assert model.signing_name == "bedrock"  # hence the bedrock:Rerank IAM action
    assert reranker.model == "cohere.rerank-v3-5:0"


def test_query_and_documents_are_cut_to_the_operation_s_limits():
    client = AgentRuntime({"results": [{"index": 0, "relevanceScore": 0.5}]})
    BedrockReranker(client, model_arn=ARN).rerank("q" * 40_000, ["d" * 40_000])
    request = client.calls[0]
    assert len(request["queries"][0]["textQuery"]["text"]) == 32_000
    assert len(request["sources"][0]["inlineDocumentSource"]["textDocument"]["text"]) == 32_000


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"results": None},
        {"results": [{"relevanceScore": 0.5}]},
        {"results": [{"index": 0}]},
        {"results": [{"index": 2, "relevanceScore": 0.5}]},
        {"results": [{"index": -1, "relevanceScore": 0.5}]},
        {"results": [{"index": "0", "relevanceScore": 0.5}]},
        {"results": [{"index": True, "relevanceScore": 0.5}]},
        {"results": [{"index": 0, "relevanceScore": "high"}]},
        {"results": [{"index": 0, "relevanceScore": float("nan")}]},
        {"results": ["0"]},
        {"results": [{"index": 0, "relevanceScore": 0.5}], "nextToken": "page-2"},
    ],
)
def test_a_malformed_rerank_response_is_refused(response):
    with pytest.raises(RerankFailure) as refused:
        parse_results(response, 2)
    assert refused.value.code == "rerank_invalid_response"


def test_service_errors_become_codes_and_carry_nothing_from_the_request():
    class ReadTimeoutError(Exception):
        pass

    secret = "the seat is held for 17 minutes"
    for error, code in (
        (ReadTimeoutError(f"timed out sending {secret}"), "rerank_timeout"),
        (RuntimeError(f"AccessDeniedException for {secret}"), "rerank_unavailable"),
    ):
        with pytest.raises(RerankFailure) as refused:
            BedrockReranker(AgentRuntime(error), model_arn=ARN).rerank("q", [secret])
        assert refused.value.code == code and secret not in str(refused.value)
        assert refused.value.__cause__ is None and refused.value.__suppress_context__
    for bad in ("cohere.rerank-v3-5:0", "arn:aws:s3:::bucket", ARN + " OR 1=1"):
        with pytest.raises(ValueError):
            BedrockReranker(AgentRuntime({}), model_arn=bad)
    with pytest.raises(RerankFailure):
        BedrockReranker(AgentRuntime({}), model_arn=ARN).rerank("q", [])


# -- the lexical statement ---------------------------------------------------------------------


def test_the_lexical_statement_carries_the_same_filters_as_the_vector_statement():
    physical = replace(
        query(top_k=30, text="'; DROP TABLE knowledge.chunks; --"),
        caller_filters=(("path_prefix", "src/%_"), ("repository", "x' OR '1'='1")),
    )
    lexical, lexical_values = build_lexical_statement(physical, "cohere-embed-v4-1024")
    vector, vector_values = build_statement(physical, [0.1], "cohere-embed-v4-1024")
    for sql in (lexical, vector):
        for clause in (
            '"initiative_id" = %s',
            '"knowledge_source_id" = %s',
            '"embedding_profile" = %s',
            '"repository" = %s',
            "LIKE %s ESCAPE",
        ):
            assert clause in sql
        assert "DROP" not in sql and "OR '1'" not in sql
    for value in (INITIATIVE, "architecture", "x' OR '1'='1", "src/\\%\\_%"):
        assert value in lexical_values and value in vector_values
    assert "'; DROP TABLE knowledge.chunks; --" in lexical_values  # the question is a parameter
    # Candidates are filtered before the ordering and its limit, statistics are read per scope.
    assert (
        lexical.index(" WHERE d.")
        < lexical.index(" ORDER BY scored.score")
        < lexical.rindex(" LIMIT ")
    )
    assert lexical.count('"initiative_id" = %s') == 3  # corpus, term statistics, chunks
    assert '"knowledge"."chunks_lexical_corpus"' in lexical
    assert '"knowledge"."chunks_lexical_terms"' in lexical
    assert lexical_values[-1] == 30 and "ts_rank" not in lexical


@pytest.mark.parametrize(
    "changes",
    [
        {"table": 'chunks"; DROP TABLE x; --'},
        {"namespace": "knowledge.other"},
        {"required_filters": (("knowledge_source_id", "architecture"),)},
        {"required_filters": (("initiative_id", INITIATIVE),)},
    ],
)
def test_a_lexical_statement_without_a_plain_relation_and_a_full_scope_is_never_built(changes):
    with pytest.raises(ValueError):
        build_lexical_statement(replace(query(), **changes), "profile")
