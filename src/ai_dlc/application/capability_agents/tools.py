"""How capability agents use governed tools, and how each result becomes evidence.

A binding says which governed tool an agent may *ask* for and how to name the source it touched.
It never grants anything: discovery, authorization, tool policy, approvals and Resource Bindings
are enforced by the tool providers behind the harness ``ToolProvider`` port.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .contracts import SourceType


@dataclass(frozen=True, slots=True)
class ToolBinding:
    name: str
    source_type: SourceType
    description: str
    # First argument present names the source in the evidence ledger (logical IDs only).
    source_keys: tuple[str, ...]
    locator_keys: tuple[str, ...] = ()
    # A write goes through the idempotent write path and is never replayed automatically.
    write: bool = False


def _tool(name, source_type, description, source_keys, locator_keys=(), write=False):
    return ToolBinding(name, source_type, description, source_keys, locator_keys, write)


TOOLS: Mapping[str, ToolBinding] = MappingProxyType(
    {
        item.name: item
        for item in (
            _tool("jira_get_issue", "jira", "Read one Jira issue.", ("issue_key",)),
            _tool("jira_search_issues", "jira", "Search issues in a project.", ("project_key",)),
            _tool(
                "servicenow_get_record",
                "servicenow",
                "Read one ServiceNow record.",
                ("record_id",),
            ),
            _tool(
                "servicenow_search_records",
                "servicenow",
                "Search ServiceNow records in a scope.",
                ("scope_id",),
            ),
            _tool(
                "knowledge_search",
                "knowledge",
                "Search one logical knowledge source.",
                ("source",),
                ("query",),
            ),
            _tool(
                "git_remote_get_repository",
                "repository",
                "Read repository metadata.",
                ("repository_id",),
            ),
            _tool(
                "git_remote_list_branches",
                "repository",
                "List branches.",
                ("repository_id",),
            ),
            _tool(
                "git_remote_get_diff",
                "repository",
                "Read a diff between two refs.",
                ("repository_id",),
                ("base_ref", "head_ref"),
            ),
            _tool(
                "git_remote_get_pull_request",
                "repository",
                "Read one pull request.",
                ("repository_id",),
                ("number",),
            ),
            _tool(
                "workspace_prepare",
                "workspace",
                "Prepare the isolated task workspace for a repository.",
                ("repository_id",),
            ),
            _tool(
                "workspace_list_files",
                "workspace",
                "List tracked files under a repository-relative prefix.",
                ("repository_id",),
                ("prefix",),
            ),
            _tool(
                "workspace_read_file",
                "workspace",
                "Read one tracked file (bounded).",
                ("repository_id",),
                ("path",),
            ),
            _tool(
                "workspace_status",
                "workspace",
                "Show the workspace's change status.",
                ("repository_id",),
            ),
            _tool("workspace_diff", "workspace", "Show the workspace diff.", ("repository_id",)),
            _tool(
                "workspace_apply_patch",
                "workspace",
                "Apply a unified diff to the task workspace.",
                ("repository_id",),
                write=True,
            ),
            _tool(
                "workspace_build",
                "workspace",
                "Run the initiative's configured build profile.",
                ("repository_id",),
                ("build_profile_id",),
                write=True,
            ),
            _tool(
                "workspace_test",
                "workspace",
                "Run the initiative's configured test profile.",
                ("repository_id",),
                ("build_profile_id",),
                write=True,
            ),
            _tool(
                "workspace_commit",
                "workspace",
                "Commit selected paths in the task workspace (local only).",
                ("repository_id",),
                write=True,
            ),
            _tool(
                "artifact_read",
                "artifact",
                "Read one immutable artifact and its recorded metadata.",
                ("artifact_id",),
            ),
        )
    }
)

READ_ONLY_ENTERPRISE = (
    "jira_get_issue",
    "jira_search_issues",
    "servicenow_get_record",
    "servicenow_search_records",
    "git_remote_get_repository",
    "git_remote_list_branches",
    "git_remote_get_diff",
    "git_remote_get_pull_request",
)
READ_ONLY_WORKSPACE = (
    "workspace_prepare",
    "workspace_list_files",
    "workspace_read_file",
    "workspace_status",
    "workspace_diff",
)


class ReadOnlyToolProvider:
    """Offers and executes only an allow-list of an inner provider's tools.

    This is the trusted execution boundary for read-only capabilities: whatever a model asks for or
    an agent's own list says, a write, build, test or cleanup tool is neither discoverable nor
    callable through this provider. The inner provider keeps authorization, tool policy, repository
    scopes, resource bindings, limits, cancellation and audit.
    """

    def __init__(self, inner, allowed: tuple[str, ...]) -> None:
        self._inner, self._allowed = inner, frozenset(allowed)

    async def list_tools(self, *, context):
        return tuple(
            tool for tool in await self._inner.list_tools(context=context)
            if tool.get("name") in self._allowed
        )  # fmt: skip

    async def invoke_tool(self, name, request, *, context):
        if name not in self._allowed:
            from ai_dlc.application.agent_harness import (
                ExecutionError,
                ExecutionResult,
                ExecutionStatus,
            )

            return ExecutionResult(
                status=ExecutionStatus.FAILED,
                request_id=context.request_id,
                correlation_id=context.correlation_id,
                trace_id=context.trace_id,
                error=ExecutionError(
                    code="tool_not_found", message="Tool unavailable", retryable=False
                ),
            )
        return await self._inner.invoke_tool(name, request, context=context)
