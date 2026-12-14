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
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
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

    @model_validator(mode="after")
    def valid(self):
        if self.rerank_timeout_ms > self.budget_ms or self.lexical_timeout_ms > self.budget_ms:
            raise ValueError("a stage timeout cannot exceed the request budget")
        return self


class CandidateSearch(Protocol):
    """Both search legs over already-authorized queries. One list of hits per query."""

    def semantic(self, queries: Sequence): ...

    def lexical(self, queries: Sequence): ...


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
    """Runs the stages after authorization. Stateless between requests."""

    def __init__(
        self,
        search: CandidateSearch,
        reranker: Reranker | None = None,
        settings: HybridSettings | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        workers: int = 8,
    ) -> None:
        self._search, self._reranker = search, reranker
        self.settings = settings or HybridSettings()
        self._clock = clock
        # Stages run on worker threads so the request can stop waiting at its deadline. A stage
        # that is abandoned still ends by itself: each has its own statement or client timeout.
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="knowledge")

    @property
    def mode(self) -> str:
        return "hybrid_rerank" if self._reranker is not None else "hybrid"

    def _timed(self, call: Callable[[], object]) -> Future:
        def run():
            started = self._clock()
            return call(), (self._clock() - started) * 1000.0

        return self._pool.submit(run)

    def retrieve(
        self,
        request: RetrievalRequest,
        queries: Sequence[tuple[str, object]],
        *,
        check: Callable[[object, object], Hit],
        trace: RetrievalTrace,
    ) -> list[RetrievedChunk]:
        settings = self.settings
        started = self._clock()
        deadline = started + settings.budget_ms / 1000.0
        trace.rerank_model = getattr(self._reranker, "model", None)
        physical = [
            replace(query, top_k=settings.candidates_per_leg)  # type: ignore[type-var]
            for _, query in queries
        ]
        futures = {
            "semantic": self._timed(lambda: self._search.semantic(physical)),
            "lexical": self._timed(lambda: self._search.lexical(physical)),
        }
        lists: dict[str, list[Candidate]] = {}
        for leg in LEGS:
            try:
                found, elapsed = futures[leg].result(timeout=max(deadline - self._clock(), 0.0))
            except FutureTimeout:
                futures[leg].cancel()
                trace.degraded.append(f"{leg}_timeout")
                continue
            except Exception:  # noqa: BLE001 - a leg's failure is a code, never its detail
                trace.degraded.append(f"{leg}_unavailable")
                continue
            trace.duration_ms[leg] = elapsed
            if not isinstance(found, list | tuple) or len(found) != len(queries):
                trace.degraded.append(f"{leg}_unavailable")
                continue
            candidates = []
            for (source, query), hits in zip(queries, found, strict=True):
                # Isolation is checked here, on every candidate, before fusion or reranking.
                for raw in list(hits)[: settings.candidates_per_leg]:
                    hit = check(raw, query)
                    candidates.append(
                        Candidate(chunk_identity(source, hit.metadata), source, hit, hit.score)
                    )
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
        deadline: float,
        trace: RetrievalTrace,
    ) -> list[Candidate]:
        if self._reranker is None:
            return fused
        chosen, texts = shortlist(fused, self.settings)
        if len(chosen) < 2:
            return fused  # nothing to reorder
        allowed = min(self.settings.rerank_timeout_ms / 1000.0, deadline - self._clock())
        if allowed < 0.05:
            trace.degraded.append(RERANK_NO_BUDGET)
            return fused
        trace.candidates["rerank_input"] = len(chosen)
        started = self._clock()
        future = self._pool.submit(self._reranker.rerank, request.query, texts)
        try:
            ranking = validated_ranking(future.result(timeout=allowed), len(chosen))
        except FutureTimeout:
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
