"""Hybrid retrieval: semantic and BM25 candidates, rank fusion, and model-based reranking.

``KnowledgeService`` authorizes the request and resolves each logical source to a
``PhysicalQuery`` before anything here runs. This module never widens that scope:

1. Both search legs receive the service's queries unchanged apart from the candidate limit, so
   the initiative, source and mandatory filters are applied in the database for both.
2. Every candidate from either leg is re-checked by the service (``check``) before it is fused.
   One candidate outside the required filters voids the whole request.
3. The reranker receives only the text of candidates that passed that check, and its answer can
   only reorder them: an index is mapped back to the candidate it was given, never to a row.

Stages degrade one at a time and say so (``RetrievalTrace.degraded``):

* one search leg fails or exceeds the request budget -> the other leg's candidates are used;
* both legs fail -> the request fails with ``knowledge_unavailable``;
* the reranker fails, times out or answers with something that is not a ranking of exactly the
  documents it was given -> the fused order is returned.

Authorization and isolation failures are never degraded. They raise.

Time and capacity. A request waits for its stages only until its deadline, but a thread that is
already inside a model or database call cannot be interrupted. So three things bound what a
stalled stage can hold on to:

* every stage is handed the request's ``Deadline`` and starts no new model call, connection or
  statement once it has passed;
* each stage (semantic, lexical, rerank) has its own ``StagePool``: a fixed number of workers
  and of waiting places. A stage that is full refuses new work at once (``*_busy``) instead of
  queueing it, and stalled embeddings can never occupy a worker a lexical search needs;
* work that waited in a pool past its deadline, or that its request gave up on, is dropped
  unstarted when a worker reaches it, and keeps its waiting place until then: abandoning work
  never makes room for more behind a stalled worker.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel

from .models import ChunkMetadata, Hit, RetrievalRequest, RetrievedChunk

Leg = Literal["semantic", "lexical"]
LEGS: tuple[Leg, ...] = ("semantic", "lexical")
# Degradation reasons. A closed set: they are metric label values.
SEMANTIC_UNAVAILABLE, SEMANTIC_TIMEOUT = "semantic_unavailable", "semantic_timeout"
LEXICAL_UNAVAILABLE, LEXICAL_TIMEOUT = "lexical_unavailable", "lexical_timeout"
RERANK_UNAVAILABLE, RERANK_TIMEOUT = "rerank_unavailable", "rerank_timeout"
RERANK_INVALID, RERANK_NO_BUDGET = "rerank_invalid_response", "rerank_skipped_no_budget"
# A stage had no free worker or waiting place: earlier requests are still inside it.
SEMANTIC_BUSY, LEXICAL_BUSY, RERANK_BUSY = "semantic_busy", "lexical_busy", "rerank_busy"
# A binding's mandatory filters narrow the corpus below the stored statistics, and BM25 over
# exactly that corpus could not be computed in time. The source gets no lexical candidates.
LEXICAL_SCOPE_TIMEOUT = "lexical_scope_timeout"
#: What a search adapter may report for one source in place of its hits.
SCOPE_REASONS = frozenset({LEXICAL_SCOPE_TIMEOUT})


class HybridSettings(ContractModel):
    """Bounds for one hybrid request. Every stage is limited in count, size and time."""

    # Most candidates each search leg may contribute, across all requested sources.
    candidates_per_leg: int = Field(default=30, ge=1, le=100)
    # Most fused candidates sent to the reranker.
    rerank_candidates: int = Field(default=20, ge=1, le=100)
    # Reciprocal Rank Fusion constant (Cormack, Clarke and Buettcher use 60).
    rrf_k: int = Field(default=60, ge=1, le=1000)
    # Whole request, from the first search to the last reranker byte.
    budget_ms: int = Field(default=8000, ge=500, le=60_000)
    rerank_timeout_ms: int = Field(default=3000, ge=100, le=30_000)
    # Reranker input: characters of one chunk, and of all chunks together.
    rerank_document_chars: int = Field(default=4000, ge=200, le=32_000)
    rerank_input_chars: int = Field(default=60_000, ge=1000, le=640_000)
    # Lexical leg: its own statement timeout, and the most distinct question terms it scores.
    lexical_timeout_ms: int = Field(default=3000, ge=100, le=30_000)
    lexical_max_terms: int = Field(default=32, ge=1, le=64)
    # Query embedding: the read timeout of one attempt of the retrieval client's model call.
    embedding_timeout_ms: int = Field(default=3000, ge=100, le=30_000)
    # Per stage (semantic, lexical, rerank): calls that may run at once, and calls that may wait
    # for a worker. A stage with neither free answers "busy" without queueing.
    stage_workers: int = Field(default=8, ge=1, le=64)
    stage_queue: int = Field(default=8, ge=0, le=256)

    @model_validator(mode="after")
    def valid(self):
        stages = (self.rerank_timeout_ms, self.lexical_timeout_ms, self.embedding_timeout_ms)
        if any(timeout > self.budget_ms for timeout in stages):
            raise ValueError("a stage timeout cannot exceed the request budget")
        return self


class StageExpired(Exception):
    """The request's deadline passed before this piece of work was started."""


class StageBusy(Exception):
    """The stage has no free worker and no free waiting place."""


class Deadline:
    """The moment a request stops waiting for its stages."""

    __slots__ = ("_at", "_clock")

    def __init__(self, at: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._at, self._clock = at, clock

    def remaining(self) -> float:
        """Seconds left; zero or less once the deadline has passed."""
        return self._at - self._clock()

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0

    def check(self) -> None:
        """Call before starting anything new: a model call, a connection, a statement."""
        if self.expired:
            raise StageExpired


@dataclass(frozen=True)
class ScopeDegraded:
    """Returned by a search leg in place of one source's hits: that source was not searched."""

    reason: str


class StagePool:
    """One stage's capacity: ``workers`` running calls and ``queue`` waiting ones, no more.

    A place is taken when work is admitted and given back by the worker that takes the work off
    the executor's queue, once, whether it then runs it, finds it cancelled, or finds its
    deadline passed. Cancelling waiting work therefore frees nothing until a worker has removed
    it, so the places in use always equal what the executor is running or still holds queued.
    The executor never sees a cancelled future of its own, so it can retain nothing extra.

    Admission never blocks. Work that is cancelled or past its deadline when a worker reaches
    it is discarded without being called.
    """

    def __init__(
        self, name: str, workers: int, queue: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"knowledge-{name}")
        self._capacity = workers + queue
        self._places = threading.BoundedSemaphore(self._capacity)
        self._held, self._lock = 0, threading.Lock()
        self._clock = clock

    @property
    def held(self) -> int:
        """Places in use: calls that are running or waiting in the executor's queue."""
        with self._lock:
            return self._held

    def _release(self) -> None:
        with self._lock:
            self._held -= 1
        self._places.release()

    def submit(self, deadline: Deadline, call: Callable[[], object]) -> Future:
        """A future of ``(result, milliseconds the call ran)``; ``StageBusy`` when full.

        Cancelling the future stops waiting work from ever being called. Its place stays taken
        until a worker discards it.
        """
        if not self._places.acquire(blocking=False):
            raise StageBusy
        with self._lock:
            self._held += 1
        # The caller's future. The executor's own future is never exposed and never cancelled.
        future: Future = Future()

        def work() -> None:
            try:
                if not future.set_running_or_notify_cancel():
                    return  # cancelled while it waited
                try:
                    deadline.check()
                    started = self._clock()
                    result = call(), (self._clock() - started) * 1000.0
                except BaseException as error:  # noqa: BLE001 - delivered through the future
                    future.set_exception(error)
                else:
                    future.set_result(result)
            finally:
                self._release()

        try:
            self._pool.submit(work)
        except BaseException:
            self._release()
            raise
        return future


class CandidateSearch(Protocol):
    """Both search legs over already-authorized queries. One list of hits per query.

    ``deadline`` is the request's: a leg starts no model call and no source query after it. In
    place of one source's hits a leg may return ``ScopeDegraded``.
    """

    def semantic(self, queries: Sequence, *, deadline: Deadline | None = None): ...

    def lexical(self, queries: Sequence, *, deadline: Deadline | None = None): ...


class RerankFailure(Exception):
    """The reranker could not produce a usable ranking. ``code`` is a degradation reason."""

    def __init__(self, code: str = RERANK_UNAVAILABLE):
        self.code = code
        super().__init__(code)


class Reranker(Protocol):
    model: str

    def rerank(self, query: str, documents: Sequence[str]) -> Sequence[tuple[int, float]]:
        """``(index into documents, relevance)`` for every document, most relevant first."""


@dataclass
class RetrievalTrace:
    """What one retrieval did, in counts, codes and milliseconds. Never a question or a chunk."""

    initiative_id: str
    mode: str  # semantic | hybrid | hybrid_rerank
    embedding_profile: str | None = None
    embedding_model: str | None = None
    rerank_model: str | None = None
    sources: int = 0
    requested: int = 0
    candidates: dict[str, int] = field(default_factory=dict)
    duration_ms: dict[str, float] = field(default_factory=dict)
    degraded: list[str] = field(default_factory=list)
    reranked: bool = False
    error_code: str | None = None

    @property
    def outcome(self) -> str:
        if self.error_code is not None:
            return "failed"
        return "degraded" if self.degraded else "ok"


class RetrievalObserver(Protocol):
    def retrieval(self, trace: RetrievalTrace) -> None: ...


def chunk_identity(source: str, metadata: ChunkMetadata) -> tuple:
    """What makes two candidates the same stored chunk.

    The source scope comes first, so the same text in two initiatives or two sources is two
    chunks. Text is not part of it beyond its hash: two documents, two revisions or two chunk
    positions with identical text stay distinct, as do two ingestions of one logical document.
    """
    return (
        metadata.initiative_id,
        source,
        metadata.knowledge_source_id,
        metadata.repository or "",
        metadata.document_id or "",
        metadata.path or "",
        metadata.revision,
        metadata.chunk_index,
        metadata.ingestion_id,
        metadata.embedding_profile,
        metadata.content_sha256,
    )


@dataclass(frozen=True)
class Candidate:
    identity: tuple
    source: str
    hit: Hit
    score: float = 0.0
    # 1-based rank in each leg that returned it.
    ranks: tuple[tuple[str, int], ...] = ()


def ranked(candidates: Sequence[Candidate], limit: int) -> list[Candidate]:
    """One leg's list: best score first, ties by identity, each chunk once."""
    ordered = sorted(candidates, key=lambda item: (-item.score, item.identity))
    seen, unique = set(), []
    for candidate in ordered:
        if candidate.identity not in seen:
            seen.add(candidate.identity)
            unique.append(candidate)
    return unique[:limit]


def reciprocal_rank_fusion(lists: dict[str, Sequence[Candidate]], *, k: int) -> list[Candidate]:
    """``score(d) = sum over lists containing d of 1 / (k + rank)``; ties by identity.

    Rank-based, so a cosine similarity and a BM25 score never have to be compared. A chunk found
    by both legs is one candidate whose score is the sum of both contributions.
    """
    fused: dict[tuple, Candidate] = {}
    for leg in sorted(lists):
        for rank, candidate in enumerate(lists[leg], start=1):
            known = fused.get(candidate.identity, replace(candidate, score=0.0, ranks=()))
            fused[candidate.identity] = replace(
                known, score=known.score + 1.0 / (k + rank), ranks=(*known.ranks, (leg, rank))
            )
    return sorted(fused.values(), key=lambda item: (-item.score, item.identity))


def rerank_text(hit: Hit) -> str:
    """What the reranker reads for one chunk: where it is from, then its text.

    A chunk of code does not contain its own file name, and a question often does. The path is
    already part of the chunk's attribution and of the same authorized row.
    """
    where = hit.metadata.path or hit.metadata.document_id or ""
    return f"{where}\n\n{hit.text}" if where else hit.text


def shortlist(
    candidates: Sequence[Candidate], settings: HybridSettings
) -> tuple[list[Candidate], list[str]]:
    """The leading candidates that fit the reranker's count and size bounds, and their texts."""
    chosen, texts, used = [], [], 0
    for candidate in candidates[: settings.rerank_candidates]:
        text = rerank_text(candidate.hit)[: settings.rerank_document_chars]
        if not text.strip():
            break  # the reranker refuses an empty document; keep the prefix contiguous
        if chosen and used + len(text) > settings.rerank_input_chars:
            break
        chosen.append(candidate)
        texts.append(text)
        used += len(text)
    return chosen, texts


def validated_ranking(result: object, size: int) -> list[tuple[int, float]]:
    """A reranker answer is usable only as a complete ranking of exactly what it was given."""
    try:
        pairs = [(index, score) for index, score in result]  # type: ignore[union-attr]
    except (TypeError, ValueError):
        raise RerankFailure(RERANK_INVALID) from None
    for index, score in pairs:
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < size:
            raise RerankFailure(RERANK_INVALID)
        if isinstance(score, bool) or not isinstance(score, int | float):
            raise RerankFailure(RERANK_INVALID)
        if not math.isfinite(score):
            raise RerankFailure(RERANK_INVALID)
    if len(pairs) != size or len({index for index, _ in pairs}) != size:
        raise RerankFailure(RERANK_INVALID)
    return [(index, float(score)) for index, score in pairs]


class HybridRetriever:
    """Runs the stages after authorization. Holds no request state between requests."""

    def __init__(
        self,
        search: CandidateSearch,
        reranker: Reranker | None = None,
        settings: HybridSettings | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._search, self._reranker = search, reranker
        self.settings = settings or HybridSettings()
        self._clock = clock
        # One pool per stage, so a stage that stalls fills only its own workers and places.
        self._stages = {
            name: StagePool(name, self.settings.stage_workers, self.settings.stage_queue, clock)
            for name in (*LEGS, "rerank")
        }

    @property
    def mode(self) -> str:
        return "hybrid_rerank" if self._reranker is not None else "hybrid"

    def retrieve(
        self,
        request: RetrievalRequest,
        queries: Sequence[tuple[str, object]],
        *,
        check: Callable[[object, object], Hit],
        trace: RetrievalTrace,
    ) -> list[RetrievedChunk]:
        settings = self.settings
        deadline = Deadline(self._clock() + settings.budget_ms / 1000.0, self._clock)
        trace.rerank_model = getattr(self._reranker, "model", None)
        physical = [
            replace(query, top_k=settings.candidates_per_leg)  # type: ignore[type-var]
            for _, query in queries
        ]
        calls = {
            "semantic": lambda: self._search.semantic(physical, deadline=deadline),
            "lexical": lambda: self._search.lexical(physical, deadline=deadline),
        }
        futures: dict[str, Future] = {}
        for leg in LEGS:
            try:
                futures[leg] = self._stages[leg].submit(deadline, calls[leg])
            except StageBusy:
                trace.degraded.append(f"{leg}_busy")
        lists: dict[str, list[Candidate]] = {}
        for leg, future in futures.items():
            try:
                found, elapsed = future.result(timeout=max(deadline.remaining(), 0.0))
            except (FutureTimeout, StageExpired, CancelledError):
                future.cancel()  # drops it if it is still waiting; a running call ends by itself
                trace.degraded.append(f"{leg}_timeout")
                continue
            except Exception:  # noqa: BLE001 - a leg's failure is a code, never its detail
                trace.degraded.append(f"{leg}_unavailable")
                continue
            trace.duration_ms[leg] = elapsed
            if not isinstance(found, list | tuple) or len(found) != len(queries):
                trace.degraded.append(f"{leg}_unavailable")
                continue
            candidates, answered = [], 0
            for (source, query), hits in zip(queries, found, strict=True):
                if isinstance(hits, ScopeDegraded):
                    known = hits.reason in SCOPE_REASONS and hits.reason.startswith(leg)
                    reason = hits.reason if known else f"{leg}_unavailable"
                    if reason not in trace.degraded:
                        trace.degraded.append(reason)
                    continue
                answered += 1
                # Isolation is checked here, on every candidate, before fusion or reranking.
                for raw in list(hits)[: settings.candidates_per_leg]:
                    hit = check(raw, query)
                    candidates.append(
                        Candidate(chunk_identity(source, hit.metadata), source, hit, hit.score)
                    )
            if not answered:
                continue  # every source was degraded: this leg has nothing to contribute
            lists[leg] = ranked(candidates, settings.candidates_per_leg)
            trace.candidates[leg] = len(lists[leg])
        if not lists:
            raise LegsUnavailable

        fuse_started = self._clock()
        fused = reciprocal_rank_fusion(lists, k=settings.rrf_k)
        trace.candidates["fused"] = len(fused)
        trace.duration_ms["fuse"] = (self._clock() - fuse_started) * 1000.0

        ordered = self._reranked(request, fused, deadline, trace)
        return [
            RetrievedChunk(
                knowledge_source_id=item.source,
                text=item.hit.text,
                score=item.score,
                metadata=item.hit.metadata,
            )
            for item in ordered[: request.top_k]
        ]

    def _reranked(
        self,
        request: RetrievalRequest,
        fused: list[Candidate],
        deadline: Deadline,
        trace: RetrievalTrace,
    ) -> list[Candidate]:
        if self._reranker is None:
            return fused
        chosen, texts = shortlist(fused, self.settings)
        if len(chosen) < 2:
            return fused  # nothing to reorder
        allowed = min(self.settings.rerank_timeout_ms / 1000.0, deadline.remaining())
        if allowed < 0.05:
            trace.degraded.append(RERANK_NO_BUDGET)
            return fused
        reranker = self._reranker
        try:
            future = self._stages["rerank"].submit(
                deadline, lambda: reranker.rerank(request.query, texts)
            )
        except StageBusy:
            trace.degraded.append(RERANK_BUSY)
            return fused
        trace.candidates["rerank_input"] = len(chosen)
        started = self._clock()
        try:
            answer, _ = future.result(timeout=allowed)
            ranking = validated_ranking(answer, len(chosen))
        except (FutureTimeout, StageExpired, CancelledError):
            future.cancel()
            trace.degraded.append(RERANK_TIMEOUT)
            return fused
        except RerankFailure as failure:
            known = {RERANK_UNAVAILABLE, RERANK_TIMEOUT, RERANK_INVALID}
            trace.degraded.append(failure.code if failure.code in known else RERANK_UNAVAILABLE)
            return fused
        except Exception:  # noqa: BLE001 - any reranker failure falls back to the fused order
            trace.degraded.append(RERANK_UNAVAILABLE)
            return fused
        finally:
            trace.duration_ms["rerank"] = (self._clock() - started) * 1000.0
        # Most relevant first; equal relevance keeps the fused order. Candidates that were not
        # sent to the reranker follow, in fused order, and are only reached by a large top_k.
        relevance = dict(ranking)
        order = sorted(range(len(chosen)), key=lambda index: (-relevance[index], index))
        trace.reranked = True
        return [replace(chosen[index], score=relevance[index]) for index in order] + fused[
            len(chosen) :
        ]


class LegsUnavailable(Exception):
    """Neither search leg produced candidates."""
