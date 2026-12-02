"""Adapt the governed local workspace handler to the harness ``ToolProvider`` port.

One instance is bound to one trusted invocation. The workspace and task identity, the initiative
revision and the approval come from the trusted context, never from tool arguments. Authorization,
exact tool policy, approval gates, Resource Binding resolution and audit stay in
``GovernedWorkspaceService``; this adapter only translates and refuses a mismatched context.
"""

import asyncio

from pydantic import JsonValue

from ai_dlc.application.agent_harness import (
    AgentContext,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
)
from ai_dlc.application.gateway.context import TrustedGatewayContext
from ai_dlc.application.tool_policy import ToolOperationRisk, operation_risk, required_permission
from ai_dlc.domain.identity import ToolPermission

from .handler import LOCAL_WORKSPACE_TOOLS, LocalWorkspaceToolHandler
from .models import POLICY_OPERATIONS, TrustedWorkspaceContext


class LocalWorkspaceToolProvider:
    def __init__(self, handler: LocalWorkspaceToolHandler, trusted: TrustedGatewayContext) -> None:
        if trusted.workspace_id is None or trusted.task_id is None:
            raise ValueError("a trusted workspace and task are required")
        self._handler = handler
        self._trusted = trusted

    def _check(self, context: AgentContext) -> None:
        resolution = self._trusted.resolution
        if (
            resolution.authorization != context.authorization
            or resolution.correlation_id != context.correlation_id
            or self._trusted.task_id != context.task_id
        ):
            raise PermissionError("trusted workspace context mismatch")

    def _workspace_context(self) -> TrustedWorkspaceContext:
        trusted = self._trusted
        return TrustedWorkspaceContext(
            resource_context=trusted.resolution,
            workspace_id=trusted.workspace_id,
            task_id=trusted.task_id,
            initiative_revision=trusted.initiative_revision,
            approval_id=trusted.approval_id,
            timeout_seconds=trusted.timeout_seconds,
            cancelled=trusted.cancelled,
        )

    async def list_tools(self, *, context: AgentContext) -> tuple[dict[str, JsonValue], ...]:
        """Coarse discovery: base permission and a repository scope. Policy runs per call."""
        self._check(context)
        auth = context.authorization
        profile = self._trusted.resolution.profile.integrations.git
        if not profile.enabled or not auth.allowed_scopes.repository_ids:
            return ()
        offered: list[dict[str, JsonValue]] = []
        for definition in self._handler.definitions():
            operation = LOCAL_WORKSPACE_TOOLS[str(definition["name"])]
            policy_operation = POLICY_OPERATIONS[operation]
            if required_permission(policy_operation) not in auth.tool_permissions:
                continue
            offered.append(
                {
                    "name": definition["name"],
                    "inputSchema": definition["inputSchema"],
                    "approvalRequired": False,
                    "retrySafe": operation_risk(policy_operation) is ToolOperationRisk.READ,
                }
            )
        return tuple(offered)

    async def invoke_tool(
        self, name: str, request: Invocation, *, context: AgentContext
    ) -> ExecutionResult:
        self._check(context)
        if name not in LOCAL_WORKSPACE_TOOLS:
            return self._failure(context, "tool_not_found")
        if ToolPermission.GIT_READ not in context.authorization.tool_permissions:
            return self._failure(context, "PERMISSION_DENIED")
        raw = await asyncio.to_thread(
            self._handler.invoke, name, request.input, context=self._workspace_context()
        )
        if raw.get("outcome") == "success" and isinstance(raw.get("data"), dict):
            return ExecutionResult(
                status=ExecutionStatus.SUCCEEDED,
                request_id=context.request_id,
                correlation_id=context.correlation_id,
                trace_id=context.trace_id,
                output=raw["data"],
            )
        error = raw.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        retryable = error.get("retryable") if isinstance(error, dict) else False
        return self._failure(
            context,
            code if isinstance(code, str) and code else "provider_execution_failed",
            retryable=retryable is True,
        )

    @staticmethod
    def _failure(context: AgentContext, code: str, *, retryable: bool = False) -> ExecutionResult:
        return ExecutionResult(
            status=ExecutionStatus.FAILED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            error=ExecutionError(
                code=code, message="Governed workspace tool failed", retryable=retryable
            ),
        )
