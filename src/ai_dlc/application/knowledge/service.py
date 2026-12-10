"""Knowledge Service: resolve Resource Bindings, then query (AIDLC-101).

This is the retrieval port and the isolation rules around it. `VectorSearch` is the seam;
`ai_dlc.adapters.knowledge.PgVectorSearch` implements it for PostgreSQL with pgvector.
"""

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
    def __init__(self, contexts, bindings, search: VectorSearch, *, environment: str = "runtime"):
        self.contexts, self.bindings, self.search = contexts, bindings, search
        self.environment = environment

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
        chunks: list[RetrievedChunk] = []
        for source, query in queries:
            try:
                hits = self.search.search(query)
            except Exception:
                raise KnowledgeError("knowledge_unavailable") from None
            required = dict(query.required_filters)
            for hit in hits[: request.top_k]:
                hit = Hit.model_validate(hit.model_dump() if isinstance(hit, Hit) else hit)
                stored = hit.metadata.model_dump()
                if any(stored.get(name) != value for name, value in required.items()):
                    # The store returned a row outside the required filters. Return nothing.
                    raise KnowledgeError("knowledge_isolation_violation")
                chunks.append(
                    RetrievedChunk(
                        knowledge_source_id=source,
                        text=hit.text,
                        score=hit.score,
                        metadata=hit.metadata,
                    )
                )
        chunks.sort(key=lambda chunk: chunk.score, reverse=True)
        return RetrievalResult(chunks=tuple(chunks[: request.top_k]))
