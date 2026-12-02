"""Logical knowledge retrieval behind Resource Bindings (AIDLC-101)."""

from .models import ChunkMetadata, Hit, RetrievalRequest, RetrievalResult, RetrievedChunk
from .service import KnowledgeError, KnowledgeService, PhysicalQuery, VectorSearch

__all__ = [
    "ChunkMetadata",
    "Hit",
    "KnowledgeError",
    "KnowledgeService",
    "PhysicalQuery",
    "RetrievalRequest",
    "RetrievalResult",
    "RetrievedChunk",
    "VectorSearch",
]
