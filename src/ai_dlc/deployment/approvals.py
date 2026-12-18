"""Durable approvals for a deployment: one store every workload reads.

An approval is requested, decided and consumed in different workloads: a reviewer decides in
the control plane, an agent runtime names the approval its task was given, and a Gateway
target function checks it before an approval-gated operation reaches a provider. With the
records in the operational table all three see the same decision, and the target's check is
the enforcement point: whatever the runtime sends, the operation runs only if a stored,
approved record matches this principal, initiative, operation and target exactly.

Tool policy is unchanged. It still decides ALLOW, DENY or REQUIRE_APPROVAL; this module only
supplies the approval the last of those asks for.
"""

from __future__ import annotations

from ai_dlc.adapters.approval.dynamodb import DynamoDbApprovalRepository
from ai_dlc.application.approval import ApprovalService
from ai_dlc.application.approval.models import ApprovalStatus
from ai_dlc.application.audit.trail import AuditingApprovalRepository

from .platform import Platform


class InteractiveIdentityVerifier:
    """A principal is a person when the deployment's interactive identity provider issued
    the token. The deployment's only OIDC client is the console's sign-in client; it must not
    be given a machine (client-credentials) grant, which is a stated deployment prerequisite.
    """

    def __init__(self, provider: str) -> None:
        self._provider = provider

    def is_human(self, principal) -> bool:
        return getattr(principal, "provider", None) == self._provider


def approval_repository(platform: Platform, audit=None):
    repository = DynamoDbApprovalRepository(platform.clients.dynamodb, platform.config.table_name)
    return repository if audit is None else AuditingApprovalRepository(repository, audit)


def approval_service(platform: Platform, repository) -> ApprovalService:
    return ApprovalService(
        platform.tool_policy,
        platform.authorization,
        repository,
        InteractiveIdentityVerifier(platform.config.identity_provider),
    )


class LinkedApprovalLookup:
    """The approval an agent runtime names for a task: the newest approved one a person
    linked to that task. Naming one grants nothing; the target function checks it."""

    def __init__(self, executions, workspaces, approvals) -> None:
        self._executions, self._workspaces, self._approvals = executions, workspaces, approvals

    def approval_for(self, context, task_id: str):
        from ai_dlc.composition.capability_agents import WriteApproval

        try:
            scope = self._executions.task_for(context.initiative_id, context.session_id)
            if scope is None or scope[1] != task_id:
                return WriteApproval()
            links = self._workspaces.list_approvals(
                context.initiative_id, scope[0], task_id, limit=50, cursor=None
            ).items
            for link in sorted(links, key=lambda item: item.linked_at, reverse=True):
                record = self._approvals.get(link.approval_id)
                if (
                    record.status is ApprovalStatus.APPROVED
                    and record.initiative_id == context.initiative_id
                ):
                    return WriteApproval(approval_id=record.approval_id)
        except Exception:  # noqa: BLE001 - an unreadable store means no approval
            return WriteApproval()
        return WriteApproval()
