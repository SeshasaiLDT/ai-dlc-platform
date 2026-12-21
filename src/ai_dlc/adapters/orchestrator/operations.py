"""Operational-state operations for the authenticated ``POST /invocations`` host.

Each entry maps a strict operation envelope to one application-service call. The principal
is always the authenticated caller; nothing in the payload supplies identity or permissions.
"""

import inspect

from pydantic import ValidationError

from ai_dlc.application.artifacts import service as artifacts
from ai_dlc.application.artifacts.ports import ArtifactError
from ai_dlc.application.audit import trail as audit
from ai_dlc.application.console import access as console_access
from ai_dlc.application.console import admin as console_admin
from ai_dlc.application.console import approvals as console_approvals
from ai_dlc.application.console import connections as console_connections
from ai_dlc.application.console import models as console_models
from ai_dlc.application.console import routing as console_routing
from ai_dlc.application.console.errors import ConsoleError
from ai_dlc.application.observability import metrics_query, trace_query
from ai_dlc.application.planning import PlanError
from ai_dlc.application.workspace import execution
from ai_dlc.application.workspace import service as workspace
from ai_dlc.application.workspace.ports import WorkspaceError

# operation -> (Dependencies attribute, request model, service method name)
OPERATIONS: dict[str, tuple[str, type, str]] = {
    "workspace.create": ("workspaces", workspace.CreateWorkspace, "create"),
    "workspace.list": ("workspaces", workspace.ListWorkspaces, "list"),
    "workspace.open": ("workspaces", workspace.WorkspaceRef, "open"),
    "workspace.update": ("workspaces", workspace.UpdateWorkspace, "update"),
    "workspace.archive": ("workspaces", workspace.ArchiveWorkspace, "archive"),
    "session.start": ("workspaces", workspace.StartSession, "start_session"),
    "session.end": ("workspaces", workspace.EndSession, "end_session"),
    "session.append_event": ("workspaces", workspace.AppendSessionEvent, "append_event"),
    "session.list": ("workspaces", workspace.ListWorkspaceItems, "list_sessions"),
    "session.events": ("workspaces", workspace.ListSessionEvents, "list_events"),
    "task.create": ("workspaces", workspace.CreateTask, "create_task"),
    "task.get": ("workspaces", workspace.TaskRef, "get_task"),
    "task.list": ("workspaces", workspace.ListWorkspaceItems, "list_tasks"),
    "task.link_approval": ("workspaces", workspace.LinkApproval, "link_approval"),
    "task.approvals": ("workspaces", workspace.ListTaskItems, "list_approvals"),
    "task.submit_plan": ("tasks", execution.SubmitPlan, "submit_plan"),
    "task.start": ("tasks", workspace.TaskRef, "start"),
    "task.status": ("tasks", workspace.TaskRef, "status"),
    "task.resume": ("tasks", workspace.TaskRef, "resume"),
    "task.cancel": ("tasks", workspace.TaskRef, "cancel"),
    "task.trace": ("traces", trace_query.TraceRequest, "task_trace"),
    "metrics.initiative": ("metrics", metrics_query.MetricsRequest, "initiative_metrics"),
    "audit.list": ("audit", audit.ListAuditEvents, "list"),
    "artifact.publish": ("artifacts", artifacts.PublishArtifact, "publish"),
    "artifact.publish_step_output": (
        "artifacts",
        artifacts.PublishStepOutput,
        "publish_step_output",
    ),
    "artifact.get": ("artifacts", artifacts.ArtifactRef, "get"),
    "artifact.body": ("artifacts", artifacts.ArtifactRef, "body"),
    "artifact.lineage": ("artifacts", artifacts.ArtifactRef, "lineage"),
    "artifact.approve": ("artifacts", artifacts.ArtifactRef, "approve"),
    "artifact.list": ("artifacts", workspace.ListWorkspaceItems, "list_workspace"),
    "artifact.list_task": ("artifacts", workspace.ListTaskItems, "list_task"),
    "artifact.reconcile": ("artifacts", artifacts.ReconcileArtifacts, "reconcile"),
    # Epic AIDLC-10: browser-facing access, routing, approval review and administration.
    "initiative.list": ("access", console_access.ListInitiatives, "list"),
    "access.get": ("access", console_access.AccessRequest, "get"),
    "route.resolve": ("routing", console_routing.RouteRequest, "resolve"),
    "approval.list": ("approval_review", console_approvals.ListApprovals, "list"),
    "approval.get": ("approval_review", console_approvals.ApprovalRef, "get"),
    "approval.approve": ("approval_review", console_approvals.DecideApproval, "approve"),
    "approval.reject": ("approval_review", console_approvals.DecideApproval, "reject"),
    "initiative.admin.list": ("administration", console_access.ListInitiatives, "platform_list"),
    "initiative.admin.get": ("administration", console_admin.InitiativeRef, "platform_get"),
    "initiative.admin.validate": (
        "administration",
        console_admin.ProfileChange,
        "platform_validate",
    ),
    "initiative.admin.activate": (
        "administration",
        console_admin.ActivateConfiguration,
        "platform_activate",
    ),
    "initiative.admin.delete": (
        "administration",
        console_admin.DeleteInitiative,
        "platform_delete",
    ),
    "initiative.onboard": ("administration", console_admin.OnboardInitiative, "onboard"),
    "initiative.options": ("administration", console_admin.InitiativeRef, "options"),
    "initiative.get": ("administration", console_admin.InitiativeRef, "get"),
    "initiative.validate": ("administration", console_admin.ProfileChange, "validate"),
    "initiative.activate": ("administration", console_admin.ActivateConfiguration, "activate"),
    "initiative.revisions": ("administration", console_admin.InitiativeRef, "revisions"),
    "membership.list": ("administration", console_admin.InitiativeRef, "members"),
    "membership.set": ("administration", console_admin.SetMembership, "set_member"),
    # Connections and model configuration.
    "platform.access": ("access", console_access.PlatformAccessRequest, "platform"),
    "platform.status": ("status", console_connections.Scope, "get"),
    "audit.platform": ("platform_audit", audit.ListPlatformAuditEvents, "list"),
    "connection.catalog": ("connections", console_connections.Scope, "catalog"),
    "connection.list": ("connections", console_connections.Scope, "list"),
    "connection.get": ("connections", console_connections.ConnectionRef, "get"),
    "connection.create": ("connections", console_connections.CreateConnection, "create"),
    "connection.update": ("connections", console_connections.UpdateConnection, "update"),
    "connection.set_status": (
        "connections",
        console_connections.SetConnectionStatus,
        "set_status",
    ),
    "connection.test": ("connections", console_connections.ConnectionRef, "test"),
    "connection.rotate": ("connections", console_connections.RotateConnection, "rotate"),
    "connection.targets": ("connections", console_connections.ListTargets, "targets"),
    "connection.assignments": (
        "connections",
        console_connections.AssignmentScope,
        "assignments",
    ),
    "connection.assign": ("connections", console_connections.AssignConnection, "assign"),
    "connection.unassign": ("connections", console_connections.UnassignConnection, "unassign"),
    "model.list": ("models", console_connections.Scope, "list"),
    "model.available": ("models", console_models.NoRequest, "available"),
    "model.register": ("models", console_models.RegisterModel, "register"),
    "model.update": ("models", console_models.UpdateModel, "update"),
    "model.set_enabled": ("models", console_models.SetModelEnabled, "set_enabled"),
}


def error_status(code: str) -> int:
    if code == "authorization_failed":
        return 403
    if code.endswith("_not_found"):
        return 404
    if code.endswith(("_storage_failed", "_not_configured", "_unavailable")) or code in {
        "plan_persistence_failed"
    }:
        return 503
    if code.startswith("invalid_"):
        return 400
    return 409


async def dispatch(dependencies, payload: dict, principal) -> tuple[int, dict]:
    attribute, model, method = OPERATIONS[payload["operation"]]
    service = getattr(dependencies, attribute, None)
    if service is None:
        return 503, {"error": f"{attribute}_not_configured"}
    if set(payload) != {"operation", "request"}:
        return 400, {"error": "invalid_request"}
    try:
        request = model.model_validate(payload["request"])
    except ValidationError:
        return 400, {"error": "invalid_request"}
    try:
        result = getattr(service, method)(request, principal)
        if inspect.isawaitable(result):
            result = await result
    except (WorkspaceError, PlanError, ArtifactError, ConsoleError) as error:
        return error_status(error.code), {"error": error.code}
    except (ValidationError, ValueError):
        return 400, {"error": "invalid_request"}
    return 200, result.model_dump(mode="json")
