"""Knowledge Service: resolve Resource Bindings, then query (AIDLC-101).

This is the retrieval port and the isolation rules around it. `VectorSearch` is the seam;
`ai_dlc.adapters.knowledge.PgVectorSearch` implements it for PostgreSQL with pgvector.

With a `HybridRetriever` the same authorized queries feed a semantic and a lexical search,
whose candidates are fused and optionally reranked (see `hybrid.py`). Without one, retrieval
is the semantic search it has always been. Authorization, binding resolution and the check of
every returned row against the required filters are the same code in both modes.
"""

import time
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection
from ai_dlc.application.resource_bindings.models import (
    KnowledgeBinding,
    KnowledgeIsolation,
    LogicalResourceRef,
    ResourceAccess,
    ResourceType,
)
from ai_dlc.domain.identity import Principal

from .hybrid import HybridRetriever, LegsUnavailable, RetrievalObserver, RetrievalTrace
from .models import (
    RESERVED_FILTER_FIELDS,
    Hit,
    RetrievalRequest,
    RetrievalResult,
    RetrievedChunk,
)


class KnowledgeError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class PhysicalQuery:
    """Everything an adapter needs. Built only by the service, from a resolved binding."""

    connection_alias: str
    table: str
    namespace: str | None
    isolation: KnowledgeIsolation
    # Conjunction. Always contains initiative_id and knowledge_source_id.
    required_filters: tuple[tuple[str, str], ...]
    caller_filters: tuple[tuple[str, str], ...]
    query: str
    top_k: int


class VectorSearch(Protocol):
    def search(self, query: PhysicalQuery) -> list[Hit]:
        """Apply every filter in the database query, before the vector ordering's LIMIT."""


class KnowledgeService:
    def __init__(
        self,
        contexts,
        bindings,
        search: VectorSearch,
        *,
        environment: str = "runtime",
        hybrid: HybridRetriever | None = None,
        observers: tuple[RetrievalObserver, ...] = (),
    ):
        self.contexts, self.bindings, self.search = contexts, bindings, search
        self.environment = environment
        self.hybrid, self.observers = hybrid, tuple(observers)

    @staticmethod
    def _checked(hit, query: PhysicalQuery) -> Hit:
        """A row is returned or handed to a later stage only if it matches the required filters."""
        hit = Hit.model_validate(hit.model_dump() if isinstance(hit, Hit) else hit)
        stored = hit.metadata.model_dump()
        if any(stored.get(name) != value for name, value in query.required_filters):
            # The store returned a row outside the required filters. Return nothing.
            raise KnowledgeError("knowledge_isolation_violation")
        return hit

    def _observe(self, trace: RetrievalTrace, started: float) -> None:
        trace.duration_ms["total"] = (time.monotonic() - started) * 1000.0
        for observer in self.observers:
            try:
                observer.retrieval(trace)
            except Exception:  # noqa: BLE001 - telemetry never changes a retrieval's outcome
                continue

    def _physical(self, request: RetrievalRequest, source: str, trusted) -> PhysicalQuery:
        try:
            details = self.bindings.resolve(
                LogicalResourceRef(ResourceType.KNOWLEDGE, source),
                context=trusted.resolution,
                access=ResourceAccess.READ,
            ).binding.details
        except Exception:
            # Unknown, disabled, out of scope and not permitted look the same to the caller.
            raise KnowledgeError("knowledge_source_not_found") from None
        if not isinstance(details, KnowledgeBinding):
            raise KnowledgeError("knowledge_source_not_found")
        initiative_id = trusted.resolution.authorization.initiative_id
        required = {
            # From trusted context, in every topology, whatever the binding says.
            "initiative_id": initiative_id,
            "knowledge_source_id": source,
        }
        for item in details.mandatory_filters:
            if required.setdefault(item.field, item.value) != item.value:
                # A binding that would point this initiative at another's rows.
                raise KnowledgeError("knowledge_binding_invalid")
        if details.isolation is KnowledgeIsolation.FILTERED_SHARED_LOCATION and not any(
            item.field == "initiative_id" for item in details.mandatory_filters
        ):
            raise KnowledgeError("knowledge_binding_invalid")
        caller = tuple(
            sorted((k, v) for k, v in request.filters.items() if k not in RESERVED_FILTER_FIELDS)
        )
        if any(name in required for name, _ in caller):
            raise KnowledgeError("invalid_request")
        return PhysicalQuery(
            connection_alias=details.connection_alias,
            table=details.table,
            namespace=details.namespace,
            isolation=details.isolation,
            required_filters=tuple(sorted(required.items())),
            caller_filters=caller,
            query=request.query,
            top_k=request.top_k,
        )

    def retrieve(self, request: RetrievalRequest, principal: Principal) -> RetrievalResult:
        request = RetrievalRequest.model_validate(request.model_dump())
        if not isinstance(principal, Principal):
            raise KnowledgeError("authorization_failed")
        try:
            trusted = self.contexts.resolve(
                AuthenticatedRuntimeSelection(
                    principal, request.initiative_id, self.environment, uuid4().hex
                )
            )
        except Exception:
            raise KnowledgeError("authorization_failed") from None
        # Resolve every source before querying any: one refused source refuses the request.
        queries = [(source, self._physical(request, source, trusted)) for source in request.sources]
        started = time.monotonic()
        trace = RetrievalTrace(
            initiative_id=trusted.resolution.authorization.initiative_id,
            mode="semantic" if self.hybrid is None else self.hybrid.mode,
            embedding_profile=getattr(self.search, "embedding_profile", None),
            embedding_model=getattr(self.search, "embedding_model", None),
            sources=len(queries),
            requested=request.top_k,
        )
        chunks: list[RetrievedChunk] = []
        try:
            if self.hybrid is None:
                chunks = self._semantic(request, queries, trace)
            else:
                chunks = self.hybrid.retrieve(request, queries, check=self._checked, trace=trace)
        except LegsUnavailable:
            trace.error_code = "knowledge_unavailable"
            raise KnowledgeError("knowledge_unavailable") from None
        except KnowledgeError as error:
            trace.error_code = error.code
            raise
        except Exception:
            # The store's own failure propagates unchanged; telemetry records only that it failed.
            trace.error_code = "knowledge_unavailable"
            raise
        else:
            trace.candidates["returned"] = len(chunks)
        finally:
            self._observe(trace, started)
        return RetrievalResult(chunks=tuple(chunks))

    def _semantic(self, request: RetrievalRequest, queries, trace: RetrievalTrace):
        chunks: list[RetrievedChunk] = []
        found = 0
        for source, query in queries:
            started = time.monotonic()
            try:
                hits = self.search.search(query)
            except Exception:
                raise KnowledgeError("knowledge_unavailable") from None
            trace.duration_ms["semantic"] = (
                trace.duration_ms.get("semantic", 0.0) + (time.monotonic() - started) * 1000.0
            )
            for hit in hits[: request.top_k]:
                hit = self._checked(hit, query)
                found += 1
                chunks.append(
                    RetrievedChunk(
                        knowledge_source_id=source,
                        text=hit.text,
                        score=hit.score,
                        metadata=hit.metadata,
                    )
                )
        trace.candidates["semantic"] = found
        chunks.sort(key=lambda chunk: chunk.score, reverse=True)
        return chunks[: request.top_k]
