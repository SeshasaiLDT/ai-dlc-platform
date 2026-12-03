"""Expose logical knowledge retrieval to agents as one governed, read-only harness tool.

The tool adds no authority. ``KnowledgeService`` resolves the caller's Resource Binding and
always applies the trusted initiative and source filters before it queries a vector store.
Agent arguments name a logical source and a query, never a connection, table or filter field
that could cross an initiative boundary.
"""

import asyncio

from pydantic import Field, JsonValue, ValidationError

from ai_dlc.application.agent_harness import (
    AgentContext,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
)
from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.planning.models import Identifier
from ai_dlc.domain.identity import ToolPermission

from .models import CALLER_FILTER_FIELDS, RetrievalRequest
from .service import KnowledgeError, KnowledgeService

TOOL_NAME = "knowledge_search"
MAX_TEXT = 1500


class KnowledgeSearchArguments(ContractModel):
    source: Identifier
    query: str = Field(min_length=1, max_length=1000)
    top_k: int = Field(default=5, ge=1, le=20)
    # Only the metadata fields the retrieval contract lets a caller narrow by.
    filters: dict[str, str] = Field(default_factory=dict, max_length=len(CALLER_FILTER_FIELDS))


class KnowledgeToolProvider:
    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    async def list_tools(self, *, context: AgentContext) -> tuple[dict[str, JsonValue], ...]:
        if ToolPermission.KNOWLEDGE_READ not in context.authorization.tool_permissions:
            return ()
        return (
            {
                "name": TOOL_NAME,
                "description": "Search one logical knowledge source of the current initiative.",
                "inputSchema": KnowledgeSearchArguments.model_json_schema(),
                "approvalRequired": False,
                "retrySafe": True,
            },
        )

    async def invoke_tool(
        self, name: str, request: Invocation, *, context: AgentContext
    ) -> ExecutionResult:
        if name != TOOL_NAME:
            return self._error(context, "tool_not_found")
        if ToolPermission.KNOWLEDGE_READ not in context.authorization.tool_permissions:
            return self._error(context, "PERMISSION_DENIED")
        try:
            arguments = KnowledgeSearchArguments.model_validate(request.input)
            retrieval = RetrievalRequest(
                initiative_id=context.initiative_id,  # trusted, never an argument
                sources=(arguments.source,),
                query=arguments.query,
                top_k=arguments.top_k,
                filters=arguments.filters,
            )
        except (ValidationError, ValueError):
            return self._error(context, "INVALID_ARGUMENT")
        try:
            found = await asyncio.to_thread(self._service.retrieve, retrieval, context.principal)
        except KnowledgeError as error:
            code = {
                "knowledge_source_not_found": "INVALID_SCOPE",
                "authorization_failed": "PERMISSION_DENIED",
                "knowledge_unavailable": "provider_unavailable",
            }.get(error.code, error.code)
            return self._error(context, code, retryable=error.code == "knowledge_unavailable")
        chunks = [
            {
                "score": round(chunk.score, 6),
                "text": chunk.text[:MAX_TEXT],
                "source_class": chunk.metadata.source_class,
                "repository": chunk.metadata.repository,
                "document_id": chunk.metadata.document_id,
                "path": chunk.metadata.path,
                "revision": chunk.metadata.revision,
            }
            for chunk in found.chunks
        ]
        return ExecutionResult(
            status=ExecutionStatus.SUCCEEDED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            output={"source": arguments.source, "chunks": chunks},
        )

    @staticmethod
    def _error(context: AgentContext, code: str, *, retryable: bool = False) -> ExecutionResult:
        return ExecutionResult(
            status=ExecutionStatus.FAILED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            error=ExecutionError(
                code=code, message="Knowledge retrieval failed", retryable=retryable
            ),
        )
