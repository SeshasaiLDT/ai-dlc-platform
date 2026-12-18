"""Hybrid retrieval without a database: fusion, bounds, reranker validation and fallbacks.

The stores and the reranker here are in-memory doubles, so these checks run everywhere. What the
SQL does, and the whole path as deployed, is in ``tests/test_hybrid_retrieval_postgres.py``.
"""

import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from ai_dlc.adapters.knowledge.pgvector import (
    PgVectorSearch,
    build_lexical_statement,
    build_statement,
    lexical_scope_is_filtered,
)
from ai_dlc.adapters.knowledge.rerank import BedrockReranker, parse_results
from ai_dlc.application.knowledge import Hit, KnowledgeError, RetrievalRequest
from ai_dlc.application.knowledge.hybrid import (
    Candidate,
    Deadline,
    HybridRetriever,
    HybridSettings,
    LegsUnavailable,
    RerankFailure,
    RetrievalTrace,
    ScopeDegraded,
    StageBusy,
    StageExpired,
    StagePool,
    chunk_identity,
    ranked,
    reciprocal_rank_fusion,
    shortlist,
    validated_ranking,
)
from ai_dlc.application.knowledge.service import KnowledgeService, PhysicalQuery
from ai_dlc.application.resource_bindings.models import KnowledgeIsolation, ResourceType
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

    def semantic(self, queries, *, deadline=None):
        return self._leg("semantic", queries)

    def lexical(self, queries, *, deadline=None):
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
    if "budget_ms" in changes:  # a short budget shortens the stage timeouts left unset
        for stage in ("embedding_timeout_ms", "rerank_timeout_ms", "lexical_timeout_ms"):
            changes.setdefault(stage, min(3000, changes["budget_ms"]))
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

    def slow(queries, *, deadline=None):
        now[0] += 0.49  # the search used all but 10 ms of a 500 ms budget
        return original(queries)

    store.semantic = slow
    reranker = Scripted()
    retriever = HybridRetriever(
        store,
        reranker,
        HybridSettings(
            budget_ms=500, rerank_timeout_ms=400, lexical_timeout_ms=400, embedding_timeout_ms=400
        ),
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
    store.lexical = lambda queries, deadline=None: [[], []]  # two lists for one query
    chunks, trace = run(store)
    assert names(chunks) == ["s"] and trace.degraded == ["lexical_unavailable"]


# -- a stalled stage cannot starve the others ----------------------------------------------------


class Stalling(Store):
    """A store whose embeddings hang until released. Lexical search stays healthy."""

    def __init__(self):
        super().__init__({"architecture": [hit("s", 0.9)]}, {"architecture": [hit("l", 4.0)]})
        self.release, self.embeddings = threading.Event(), []

    def semantic(self, queries, *, deadline=None):
        self.embeddings.append(threading.current_thread().name)
        self.release.wait(30)
        return super().semantic(queries)


def test_overlapping_stalled_embeddings_leave_lexical_search_available_within_the_budget():
    """Two workers and one waiting place per stage; every embedding call hangs.

    Each request still answers from the lexical leg inside its own budget, however many
    embeddings are stuck. Requests beyond the stage's capacity are refused at once instead of
    queueing behind work that will never be awaited, and nothing that waited past its deadline
    is started when the stall ends.
    """
    budget = 0.5
    store = Stalling()
    retriever = HybridRetriever(
        store,
        None,
        HybridSettings(
            budget_ms=500, rerank_timeout_ms=400, lexical_timeout_ms=400,
            embedding_timeout_ms=400, stage_workers=2, stage_queue=1,
        ),
    )  # fmt: skip

    def one(barrier):
        barrier.wait(5)
        trace = RetrievalTrace(initiative_id=INITIATIVE, mode=retriever.mode)
        request = RetrievalRequest(initiative_id=INITIATIVE, sources=("architecture",), query="q")
        started = time.monotonic()
        chunks = retriever.retrieve(
            request, [("architecture", query())], check=KnowledgeService._checked, trace=trace
        )
        return names(chunks), tuple(trace.degraded), time.monotonic() - started

    def wave(size=3):
        barrier = threading.Barrier(size)
        with ThreadPoolExecutor(max_workers=size) as callers:
            return [f.result(10) for f in [callers.submit(one, barrier) for _ in range(size)]]

    first, second = wave(), wave()
    assert not store.release.is_set()  # every answer below came while the embeddings hung
    for found, _, elapsed in first + second:
        assert found == ["l"]  # the lexical leg answered every request
        assert elapsed < budget + 0.5
    # First wave: two embeddings run, one waits; all three are abandoned at the deadline.
    assert Counter(reasons for _, reasons, _ in first) == {("semantic_timeout",): 3}
    # Second wave: both workers are still stuck, and the request the first wave abandoned in
    # the waiting place is still there until a worker removes it. All three are refused at once.
    assert Counter(reasons for _, reasons, _ in second) == {("semantic_busy",): 3}
    assert max(elapsed for _, _, elapsed in second) < budget
    assert retriever._stages["semantic"].held == 3 and retriever._stages["lexical"].held == 0
    assert len(store.embeddings) == 2  # only the two workers ever started an embedding
    assert len(store.seen["lexical"]) == 6

    # The stall ends. Nothing that was queued and abandoned starts now.
    store.release.set()
    for _ in range(100):  # the two stuck workers finish and capacity returns
        found, reasons, _ = one(threading.Barrier(1))
        if not reasons:
            break
        time.sleep(0.02)
    assert found == ["l", "s"] and reasons == ()
    assert len(store.embeddings) == 3  # the two that hung and this one


def test_work_that_waited_past_its_deadline_is_never_started():
    now = [0.0]
    pool = StagePool("semantic", workers=1, queue=1, clock=lambda: now[0])
    release, calls = threading.Event(), []

    def stuck():
        calls.append("stuck")
        release.wait(30)
        return "late"

    running = pool.submit(Deadline(10.0, lambda: now[0]), stuck)
    waiting = pool.submit(Deadline(1.0, lambda: now[0]), lambda: calls.append("stale"))
    with pytest.raises(StageBusy):  # one running, one waiting: full, and refused without waiting
        pool.submit(Deadline(10.0, lambda: now[0]), lambda: calls.append("refused"))
    now[0] = 2.0  # the waiting request's deadline passes while the worker is still stuck
    release.set()
    assert running.result(5)[0] == "late"
    with pytest.raises(StageExpired):
        waiting.result(5)
    assert calls == ["stuck"]
    # Both places are free again.
    assert pool.submit(Deadline(10.0, lambda: now[0]), lambda: "next").result(5)[0] == "next"


def test_abandoned_work_behind_a_stalled_worker_keeps_its_place_until_a_worker_removes_it():
    """One worker, stalled, and one waiting place: a hundred requests come, time out and go.

    Cancelling waiting work does not take it off the executor's queue, so it must not free its
    place either. Otherwise every abandoned request would let one more be queued behind the
    same stalled worker.
    """
    now = [0.0]
    pool = StagePool("semantic", workers=1, queue=1, clock=lambda: now[0])
    queue = pool._pool._work_queue  # what the executor actually holds
    release, entered, calls = threading.Event(), threading.Event(), []

    def stuck():
        calls.append("stuck")
        entered.set()
        release.wait(30)

    running = pool.submit(Deadline(1000.0, lambda: now[0]), stuck)
    assert entered.wait(5)
    outcomes, abandoned = Counter(), []
    for attempt in range(100):
        now[0] += 1.0
        try:
            waiting = pool.submit(
                Deadline(now[0] + 0.5, lambda: now[0]),
                lambda attempt=attempt: calls.append(f"stale-{attempt}"),
            )
        except StageBusy:
            outcomes["busy"] += 1
        else:
            outcomes["admitted"] += 1
            abandoned.append(waiting)
            if attempt % 2 == 0:
                assert waiting.cancel()  # the request stopped waiting, as on a timeout
        # Never more than the one waiting place, in the pool's count and in the real queue.
        assert pool.held == 2 and queue.qsize() == 1
    # Only the first was admitted. Every other one was refused at once.
    assert outcomes == {"admitted": 1, "busy": 99}

    release.set()
    running.result(5)
    for _ in range(500):  # the worker takes the abandoned item off the queue and discards it
        if pool.held == 0:
            break
        time.sleep(0.01)
    assert pool.held == 0 and queue.qsize() == 0
    assert calls == ["stuck"]  # nothing abandoned was ever called
    assert abandoned[0].cancelled()

    # The same again with work that nobody cancelled but whose deadline passed while it waited.
    release.clear()
    entered.clear()
    running = pool.submit(Deadline(now[0] + 1000.0, lambda: now[0]), stuck)
    assert entered.wait(5)
    expiring = pool.submit(Deadline(now[0] + 0.5, lambda: now[0]), lambda: calls.append("late"))
    for _ in range(100):
        now[0] += 1.0
        with pytest.raises(StageBusy):
            pool.submit(Deadline(now[0] + 0.5, lambda: now[0]), lambda: calls.append("extra"))
        assert pool.held == 2 and queue.qsize() == 1
    release.set()
    running.result(5)
    with pytest.raises(StageExpired):
        expiring.result(5)
    assert calls == ["stuck", "stuck"]

    # Each place was given back exactly once: full capacity again, and not one place more.
    for _ in range(500):
        if pool.held == 0:
            break
        time.sleep(0.01)
    release.clear()
    entered.clear()
    again = pool.submit(Deadline(now[0] + 1000.0, lambda: now[0]), stuck)
    assert entered.wait(5)
    queued = pool.submit(Deadline(now[0] + 1000.0, lambda: now[0]), lambda: "ran")
    with pytest.raises(StageBusy):
        pool.submit(Deadline(now[0] + 1000.0, lambda: now[0]), lambda: "over capacity")
    release.set()
    again.result(5)
    assert queued.result(5)[0] == "ran"


def test_repeated_request_timeouts_behind_a_stalled_embedding_do_not_grow_the_backlog():
    store = Stalling()
    retriever = HybridRetriever(
        store,
        None,
        HybridSettings(
            budget_ms=500, rerank_timeout_ms=400, lexical_timeout_ms=400,
            embedding_timeout_ms=400, stage_workers=1, stage_queue=1,
        ),
    )  # fmt: skip
    semantic = retriever._stages["semantic"]
    seen = []
    for _ in range(12):
        trace = RetrievalTrace(initiative_id=INITIATIVE, mode=retriever.mode)
        request = RetrievalRequest(initiative_id=INITIATIVE, sources=("architecture",), query="q")
        chunks = retriever.retrieve(
            request, [("architecture", query())], check=KnowledgeService._checked, trace=trace
        )
        assert names(chunks) == ["l"]
        seen.append(trace.degraded[0])
        assert semantic.held <= 2 and semantic._pool._work_queue.qsize() <= 1
    # One ran and one waited, each until its request's deadline; the rest were refused at once.
    assert seen == ["semantic_timeout"] * 2 + ["semantic_busy"] * 10
    assert len(store.embeddings) == 1
    store.release.set()
    for _ in range(500):
        if semantic.held == 0:
            break
        time.sleep(0.01)
    assert semantic.held == 0 and len(store.embeddings) == 1  # the abandoned one never started
    trace = RetrievalTrace(initiative_id=INITIATIVE, mode=retriever.mode)
    request = RetrievalRequest(initiative_id=INITIATIVE, sources=("architecture",), query="q")
    chunks = retriever.retrieve(
        request, [("architecture", query())], check=KnowledgeService._checked, trace=trace
    )
    assert names(chunks) == ["l", "s"] and trace.degraded == []


def test_a_stalled_reranker_fills_only_its_own_stage():
    release = threading.Event()
    reranker = Scripted(lambda documents: release.wait(30) and [])
    retriever = HybridRetriever(
        fixture_store(4),
        reranker,
        HybridSettings(
            budget_ms=500, rerank_timeout_ms=100, lexical_timeout_ms=400,
            embedding_timeout_ms=400, stage_workers=1, stage_queue=0,
        ),
    )  # fmt: skip
    seen = []
    for _ in range(3):
        trace = RetrievalTrace(initiative_id=INITIATIVE, mode=retriever.mode)
        request = RetrievalRequest(initiative_id=INITIATIVE, sources=("architecture",), query="q")
        chunks = retriever.retrieve(
            request, [("architecture", query())], check=KnowledgeService._checked, trace=trace
        )
        assert names(chunks) == ["a0", "a1", "a2", "a3"]  # both search legs keep answering
        seen.append(trace.degraded)
    release.set()
    assert seen == [["rerank_timeout"], ["rerank_busy"], ["rerank_busy"]]
    assert len(reranker.calls) == 1


class Embedding:
    profile, model_id = "cohere-embed-v4-1024", "cohere.embed-v4:0"

    def __init__(self, clock=None, takes=0.0):
        self.calls, self._clock, self._takes = 0, clock, takes

    def embed(self, text):
        self.calls += 1
        if self._clock is not None:
            self._clock[0] += self._takes
        return [0.1] * 4


class Rows:
    """Stands in for the secret store and the driver: records what would have been run."""

    def __init__(self, error=None):
        self.connections, self.statements, self.error = 0, [], error

    def with_rotation(self, resource_type, alias, *, initiative_id, use):
        return use(object())

    def connect(self, secret):
        self.connections += 1
        return self

    def cursor(self):
        return self

    def execute(self, sql, parameters=()):
        self.statements.append(sql)
        if self.error is not None and "lexical_terms" in sql:
            raise self.error

    def fetchall(self):
        return []

    def rollback(self):
        pass

    close = rollback


def test_an_expired_request_starts_no_embedding_connection_or_statement():
    now = [0.0]
    rows, embedding = Rows(), Embedding(now, takes=0.6)
    search = PgVectorSearch(rows, embedding, rows.connect, statement_timeout_ms=8000)
    queries = [query("architecture"), query("codebase")]

    # Already expired: no model call at all.
    with pytest.raises(StageExpired):
        search.semantic(queries, deadline=Deadline(0.0, lambda: now[0]))
    with pytest.raises(StageExpired):
        search.lexical(queries, deadline=Deadline(0.0, lambda: now[0]))
    assert embedding.calls == 0 and rows.connections == 0

    # The embedding used up the budget: no connection is opened for either source.
    with pytest.raises(StageExpired):
        search.semantic(queries, deadline=Deadline(0.5, lambda: now[0]))
    assert embedding.calls == 1 and rows.connections == 0 and rows.statements == []

    # Time left: each statement may run for what remains and no longer.
    now[0] = 0.0
    search.semantic(queries, deadline=Deadline(2.0, lambda: now[0]))  # 1.4 s left after embedding
    search.lexical(queries, deadline=Deadline(1.0, lambda: now[0]))  # 0.4 s left, under its 3 s
    timeouts = [sql.rsplit(" ", 1)[1] for sql in rows.statements if "statement_timeout" in sql]
    assert timeouts == ["1400", "1400", "400", "400"]

    # Without a deadline (the semantic-only path) the configured bounds apply unchanged.
    rows.statements.clear()
    search.search(queries[0])
    assert "SET LOCAL statement_timeout = 8000" in rows.statements


class SlowSecrets:
    """The real ``ConnectionSecrets`` over a store whose every read takes time on the clock."""

    def __init__(self, clock, *, read_takes=0.0, rotate=False):
        from ai_dlc.application.secrets import ConnectionSecrets
        from ai_dlc.application.secrets.models import StoredSecret

        self.clock, self.read_takes, self.rotate, self.reads = clock, read_takes, rotate, 0
        self._stored = StoredSecret
        self.secrets = ConnectionSecrets(self, environment="dev", ttl_seconds=10_000)

    def get(self, name):
        self.reads += 1
        self.clock[0] += self.read_takes
        version = f"v{self.reads}" if self.rotate else "v1"
        document = {"username": "aidlc_reader", "password": version, "host": "db", "dbname": "k"}
        return self._stored(json.dumps(document), version)


class Connections:
    """A driver double: counts what is opened, sent and closed, and can be slow or refuse."""

    def __init__(self, clock, *, connect_takes=0.0, reject_first=False):
        self.clock, self.connect_takes, self.reject_first = clock, connect_takes, reject_first
        self.attempts, self.opened, self.closed, self.statements = 0, 0, 0, []

    def connect(self, secret):
        from ai_dlc.application.secrets import CredentialRejected

        self.attempts += 1
        self.clock[0] += self.connect_takes
        if self.reject_first and self.attempts == 1:
            raise CredentialRejected
        self.opened += 1
        return self

    def cursor(self):
        return self

    def execute(self, sql, parameters=()):
        self.statements.append(sql)

    def fetchall(self):
        return []

    def rollback(self):
        pass

    def close(self):
        self.closed += 1


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
def test_a_slow_secret_lookup_leaves_no_time_and_no_connection_is_opened(leg):
    now = [0.0]
    store, driver = SlowSecrets(now, read_takes=0.7), Connections(now)
    search = PgVectorSearch(store.secrets, Embedding(), driver.connect)
    with pytest.raises(StageExpired):
        getattr(search, leg)([query()], deadline=Deadline(0.5, lambda: now[0]))
    assert store.reads == 1  # the secret was read, and that used up the budget
    assert (driver.attempts, driver.opened, driver.statements) == (0, 0, [])
    # With time to spare the same path connects, runs and closes.
    getattr(search, leg)([query()], deadline=Deadline(now[0] + 5.0, lambda: now[0]))
    assert (driver.opened, driver.closed) == (1, 1) and driver.statements


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
def test_a_slow_credential_refresh_leaves_no_time_for_a_second_connection(leg):
    now = [0.0]
    store = SlowSecrets(now, read_takes=0.0, rotate=True)
    driver = Connections(now, reject_first=True)
    search = PgVectorSearch(store.secrets, Embedding(), driver.connect)
    store.secrets.resolve(  # the cached credential the database is about to reject
        ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE
    )
    store.read_takes = 0.7  # re-reading the rotated secret is slow
    with pytest.raises(StageExpired):
        getattr(search, leg)([query()], deadline=Deadline(0.5, lambda: now[0]))
    assert store.reads == 2  # the cached version was rejected and the new one was read
    # The rejected attempt was the only one: nothing connects with the fresh credential.
    assert (driver.attempts, driver.opened, driver.statements) == (1, 0, [])
    # With time to spare the rotation path works: rejected once, then connected with the new one.
    now[0], store.read_takes, driver.attempts = 0.0, 0.0, 0
    fresh = SlowSecrets(now, rotate=True)
    search = PgVectorSearch(fresh.secrets, Embedding(), driver.connect)
    fresh.secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)
    getattr(search, leg)([query()], deadline=Deadline(5.0, lambda: now[0]))
    assert (driver.attempts, driver.opened, driver.closed) == (2, 1, 1) and driver.statements


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
def test_a_connection_that_used_up_the_budget_is_closed_without_a_statement(leg):
    now = [0.0]
    store, driver = SlowSecrets(now), Connections(now, connect_takes=0.7)
    search = PgVectorSearch(store.secrets, Embedding(), driver.connect)
    with pytest.raises(StageExpired):
        getattr(search, leg)([query()], deadline=Deadline(0.5, lambda: now[0]))
    assert (driver.opened, driver.closed) == (1, 1)  # opened too late, and closed
    assert driver.statements == []  # not even the transaction settings were sent
    # A connection that leaves time gets a statement timeout of what is left.
    driver.connect_takes = 0.2
    getattr(search, leg)([query()], deadline=Deadline(now[0] + 0.5, lambda: now[0]))
    assert (driver.opened, driver.closed) == (2, 2)
    assert "SET LOCAL statement_timeout = 300" in driver.statements


def test_the_deadline_is_handed_to_both_search_legs():
    store, seen = fixture_store(2), {}
    for leg in ("semantic", "lexical"):
        original = getattr(store, leg)

        def recording(queries, *, deadline=None, leg=leg, original=original):
            seen[leg] = deadline
            return original(queries)

        setattr(store, leg, recording)
    run(store, budget_ms=1000)
    assert seen["semantic"] is seen["lexical"] and isinstance(seen["semantic"], Deadline)
    assert 0 < seen["semantic"].remaining() <= 1.0


def test_retrieval_embeds_through_its_own_bounded_client_not_the_generation_client():
    pytest.importorskip("boto3")
    from ai_dlc.deployment import agents

    retrieval = agents.retrieval_client("us-east-1", 3000)
    config = retrieval.meta.config
    assert retrieval.meta.service_model.service_name == "bedrock-runtime"
    assert (config.connect_timeout, config.read_timeout) == (2.0, 3.0)
    assert config.retries == {"total_max_attempts": 2, "mode": "standard"}
    # The shared client that generates text keeps its own, much longer, settings.
    shared = agents.boto_clients("us-east-1", "bedrock-runtime")["bedrock-runtime"].meta.config
    assert (shared.connect_timeout, shared.read_timeout) == (5, 120)
    # botocore counts ``max_attempts: 3`` as three retries after the first call.
    assert shared.retries == {"mode": "standard", "total_max_attempts": 4}
    rerank = agents.rerank_client("us-east-1", 3000).meta.config
    assert rerank.read_timeout == 3.0 and rerank.retries["total_max_attempts"] == 1


def test_the_agent_entry_point_builds_the_retrieval_client_from_the_embedding_timeout(monkeypatch):
    from ai_dlc.deployment import agents

    built, seen = [], {}
    monkeypatch.setattr(
        agents, "boto_clients", lambda region, *names: dict.fromkeys(names, "shared")
    )
    monkeypatch.setattr(
        agents, "retrieval_client", lambda region, ms: built.append((region, ms)) or "retrieval"
    )
    monkeypatch.setattr(agents, "rerank_client", lambda region, ms: "rerank")
    monkeypatch.setattr(agents, "load_seed", lambda uri, s3_client: "seed")
    monkeypatch.setattr(agents, "build_platform", lambda config, seed, clients, **_: clients)
    monkeypatch.setattr(
        agents, "build_agent_dependencies", lambda clients, **_: seen.update(c=clients)
    )
    environ = BASE | {
        "AIDLC_DEPLOY_EMBEDDING_MODEL_ID": "cohere.embed-v4:0",
        "AIDLC_DEPLOY_RETRIEVAL_MODE": "hybrid",
        "AIDLC_DEPLOY_RETRIEVAL_SETTINGS": json.dumps({"embedding_timeout_ms": 1500}),
    }
    agents.dependencies(environ)
    assert built == [("us-east-1", 1500)]
    assert seen["c"].bedrock_retrieval == "retrieval" and seen["c"].bedrock_runtime == "shared"
    assert seen["c"].bedrock_agent_runtime is None
    # No embedding model, no knowledge retrieval, no retrieval client.
    built.clear()
    agents.dependencies(BASE | {"AIDLC_DEPLOY_EMBEDDING_MODEL_ID": ""})
    assert built == [] and seen["c"].bedrock_retrieval is None


# -- a source whose binding narrows the corpus --------------------------------------------------


def test_one_source_without_lexical_statistics_degrades_alone_and_says_why():
    store = Store(
        {"architecture": [hit("s", 0.9)], "codebase": [hit("c", 0.8, source="codebase")]},
        {"architecture": [hit("l", 4.0)]},
    )
    store.lexical = lambda queries, deadline=None: [
        [hit("l", 4.0)],
        ScopeDegraded("lexical_scope_timeout"),
    ]
    chunks, trace = run(store, sources=("architecture", "codebase"))
    assert sorted(names(chunks)) == ["c", "l", "s"]  # the other source's lexical hits are kept
    assert trace.degraded == ["lexical_scope_timeout"] and trace.outcome == "degraded"
    assert trace.candidates["lexical"] == 1 and trace.candidates["semantic"] == 2

    # Every source degraded: the lexical leg contributes nothing and semantic still answers.
    store.lexical = lambda queries, deadline=None: [ScopeDegraded("lexical_scope_timeout")] * 2
    chunks, trace = run(store, sources=("architecture", "codebase"))
    assert sorted(names(chunks)) == ["c", "s"] and "lexical" not in trace.candidates
    assert trace.degraded == ["lexical_scope_timeout"]

    # A reason outside the closed set is not passed through to telemetry.
    store.lexical = lambda queries, deadline=None: [[], ScopeDegraded("secret-db-host:5432")]
    _, trace = run(store, sources=("architecture", "codebase"))
    assert trace.degraded == ["lexical_unavailable"]


def test_a_filtered_scope_that_times_out_is_degraded_and_never_scored_with_wider_statistics():
    canceled = RuntimeError({"C": "57014", "M": "canceling statement due to statement timeout"})
    rows = Rows(canceled)
    search = PgVectorSearch(rows, Embedding(), rows.connect)
    bound = replace(
        query("codebase"),
        required_filters=(*query("codebase").required_filters, ("repository", "travel-api")),
    )
    found = search.lexical([bound])
    assert found == [ScopeDegraded("lexical_scope_timeout")]
    # One attempt, with statistics computed from the filtered chunks: the stored per-source
    # statistics are not read, before or after the timeout.
    lexical = [sql for sql in rows.statements if "lexical_terms" in sql]
    assert len(lexical) == 1 and "chunks_lexical_" not in lexical[0]
    # The whole-source path has no narrower corpus to fall back from: its failure is the leg's.
    with pytest.raises(RuntimeError):
        search.lexical([query("codebase")])
    # Any other error on a filtered scope is not reported as a timeout.
    rows.error = RuntimeError({"C": "42P01"})
    with pytest.raises(RuntimeError):
        search.lexical([bound])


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
    assert (settings.embedding_timeout_ms, settings.stage_workers, settings.stage_queue) == (
        3000,
        8,
        8,
    )
    for bad in (
        {"candidates_per_leg": 0},
        {"candidates_per_leg": 101},
        {"rerank_candidates": 0},
        {"budget_ms": 100},
        {"rerank_timeout_ms": 9000},  # longer than the budget
        {"embedding_timeout_ms": 9000},
        {"stage_workers": 0},
        {"stage_queue": -1},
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


def test_mandatory_filters_beyond_the_source_move_every_statistic_into_the_filtered_corpus():
    whole = query("codebase", top_k=30)
    bound = replace(
        whole,
        required_filters=(*whole.required_filters, ("repository", "travel-api")),
        caller_filters=(("path_prefix", "src/"),),
    )
    assert not lexical_scope_is_filtered(whole) and lexical_scope_is_filtered(bound)
    # A caller's own filter does not change which statistics apply.
    assert not lexical_scope_is_filtered(replace(whole, caller_filters=(("language", "go"),)))
    sql, values = build_lexical_statement(bound, "profile", max_terms=7)
    # No stored statistic is read: they describe the whole source.
    assert "chunks_lexical_corpus" not in sql and "chunks_lexical_terms" not in sql
    corpus = sql.split("corpus AS MATERIALIZED (")[1].split("), postings")[0]
    postings = sql.split("postings AS MATERIALIZED (")[1].split("), weighted")[0]
    for part in (corpus, postings.split(" WHERE ")[1]):
        for name in ("initiative_id", "knowledge_source_id", "repository", "embedding_profile"):
            assert f'd."{name}" = %s' in part
        assert 'd."lexical_tf" IS NOT NULL' in part
    # N and the average length count every allowed chunk; the caller's filter only marks which
    # of them may be returned, so it cannot change a document frequency either.
    assert "LIKE" not in corpus and "LIKE" not in postings.split(" WHERE ")[1]
    assert "LIKE %s ESCAPE" in postings.split(" FROM ")[0] and "WHERE p.eligible" in sql
    assert "count(*)" in sql.split("weighted AS MATERIALIZED (")[1].split("), scored")[0]
    assert values == (
        "question",
        INITIATIVE, "codebase", "travel-api", "profile",
        "src/%",
        INITIATIVE, "codebase", "travel-api", "profile",
        7, 1.2, 1.2, 0.75, 0.75, 30, 30,
    )  # fmt: skip
    assert sql.count("%s") == len(values) and "ts_rank" not in sql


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


# -- a knowledge store is a connection: its status is enforced before every query ---------------


def knowledge_runtime(store, **overrides):
    from datetime import UTC, datetime

    from ai_dlc.adapters.connections.in_memory import InMemoryConnectionRepository
    from ai_dlc.application.connections.catalog import default_catalog
    from ai_dlc.application.connections.models import Connection, endpoint_fingerprint
    from ai_dlc.application.connections.runtime import ConnectionRuntime

    now = datetime(2026, 12, 2, tzinfo=UTC)
    values = dict(
        connection_id="shared-vector",
        provider_id="pgvector",
        display_name="Shared vectors",
        secret_ref="aidlc/dev/connections/knowledge/shared-vector",
        initiatives=frozenset({INITIATIVE}),
        validated_endpoint=endpoint_fingerprint("pgvector", {}),
        revision=1,
        created_at=now,
        updated_at=now,
    )
    values.update(overrides)
    repository = InMemoryConnectionRepository()
    repository.insert(Connection(**values))
    return repository, ConnectionRuntime(repository, store.secrets, default_catalog())


def change(repository, **update):
    current = repository.find("shared-vector")
    repository.replace(
        current.model_copy(update={**update, "revision": current.revision + 1}),
        expected_revision=current.revision,
    )


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
def test_disabling_a_knowledge_connection_stops_the_next_query_with_the_secret_cached(leg):
    from ai_dlc.application.connections.models import ConnectionStatus
    from ai_dlc.application.connections.runtime import ConnectionUnavailable

    now = [0.0]
    store, driver = SlowSecrets(now), Connections(now)
    repository, runtime = knowledge_runtime(store)
    search = PgVectorSearch(store.secrets, Embedding(), driver.connect, runtime=runtime)
    run = getattr(search, leg)
    run([query()])
    assert (store.reads, driver.opened) == (1, 1)  # the credential is now cached for hours

    change(repository, status=ConnectionStatus.DISABLED)
    with pytest.raises(ConnectionUnavailable) as refused:
        run([query()])
    assert refused.value.code == "connection_disabled"
    # Refused on the connection record: no secret read, no socket, no statement.
    assert (store.reads, driver.attempts, driver.opened) == (1, 1, 1)

    change(repository, status=ConnectionStatus.ENABLED)
    run([query()])
    assert (store.reads, driver.opened) == (1, 2)  # enabled again: the cached secret serves


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
@pytest.mark.parametrize(
    ("update", "code"),
    [
        ({"initiatives": frozenset({"another-initiative"})}, "connection_not_assigned"),
        ({"initiatives": frozenset()}, "connection_not_assigned"),
        ({"validated_endpoint": None}, "connection_unvalidated"),
        ({"provider_id": "github", "settings": {"owner": "acme"}}, "connection_type_mismatch"),
    ],
)
def test_a_knowledge_query_needs_an_assigned_validated_knowledge_connection(leg, update, code):
    from ai_dlc.application.connections.runtime import ConnectionUnavailable

    now = [0.0]
    store, driver = SlowSecrets(now), Connections(now)
    repository, runtime = knowledge_runtime(store)
    search = PgVectorSearch(store.secrets, Embedding(), driver.connect, runtime=runtime)
    getattr(search, leg)([query()])  # warm the cache
    change(repository, **update)
    with pytest.raises(ConnectionUnavailable) as refused:
        getattr(search, leg)([query()])
    assert refused.value.code == code
    assert (store.reads, driver.attempts) == (1, 1)


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
def test_a_knowledge_alias_with_no_connection_record_is_refused(leg):
    from ai_dlc.adapters.connections.in_memory import InMemoryConnectionRepository
    from ai_dlc.application.connections.catalog import default_catalog
    from ai_dlc.application.connections.runtime import ConnectionRuntime, ConnectionUnavailable

    now = [0.0]
    store, driver = SlowSecrets(now), Connections(now)
    runtime = ConnectionRuntime(InMemoryConnectionRepository(), store.secrets, default_catalog())
    search = PgVectorSearch(store.secrets, Embedding(), driver.connect, runtime=runtime)
    with pytest.raises(ConnectionUnavailable) as refused:
        getattr(search, leg)([query()])
    assert refused.value.code == "connection_not_found"
    assert (store.reads, driver.attempts) == (0, 0)


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
def test_the_rotation_retry_and_the_deadline_still_apply_through_the_runtime(leg):
    now = [0.0]
    store, driver = SlowSecrets(now, rotate=True), Connections(now, reject_first=True)
    _, runtime = knowledge_runtime(store)
    search = PgVectorSearch(store.secrets, Embedding(), driver.connect, runtime=runtime)
    getattr(search, leg)([query()], deadline=Deadline(5.0, lambda: now[0]))
    assert (store.reads, driver.attempts, driver.opened, driver.closed) == (2, 2, 1, 1)
    slow = SlowSecrets(now, read_takes=0.7)
    _, runtime = knowledge_runtime(slow)
    late = Connections(now)
    search = PgVectorSearch(slow.secrets, Embedding(), late.connect, runtime=runtime)
    with pytest.raises(StageExpired):
        getattr(search, leg)([query()], deadline=Deadline(now[0] + 0.5, lambda: now[0]))
    assert late.attempts == 0
