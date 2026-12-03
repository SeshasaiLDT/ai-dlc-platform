"""Tool-approval review and decisions (AIDLC-81).

This reviews *tool approvals*: a human gate the tool policy placed in front of a high-risk action.
It is not artifact sign-off (``artifact.approve``) and not automated verification, and a decision
here never runs the action. The linked task is shown with its actual persisted state.

An approval record stores the policy decision that required it, not free text, so the "reason" is
the policy reason (an operation of this risk requires human approval under the initiative's
policy), stated as such.
"""

from __future__ import annotations

import dataclasses
from typing import Literal

from pydantic import Field

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.approval import (
    ApprovalConflictError,
    ApprovalInvalidTransitionError,
    ApprovalNotAuthorizedError,
    ApprovalNotFoundError,
)
from ai_dlc.application.approval.errors import ApprovalError
from ai_dlc.application.authorization import (
    AdminAction,
    AuthorizationDeniedError,
    AuthorizationRequest,
)
from ai_dlc.application.planning.models import Identifier
from ai_dlc.application.workspace.service import ListTaskItems
from ai_dlc.domain.approval import ApprovalStatus
from ai_dlc.domain.identity import AdminPermission, Principal

from .errors import ConsoleError


class ListApprovals(ContractModel):
    initiative_id: Identifier


class ApprovalRef(ContractModel):
    initiative_id: Identifier
    approval_id: str = Field(min_length=1, max_length=128)


class DecideApproval(ApprovalRef):
    # The version the reviewer saw. A change since then is a conflict, never a silent overwrite.
    expected_version: int = Field(ge=1, strict=True)


class LinkedTask(ContractModel):
    task_id: str
    workspace_id: str
    title: str
    state: str
    waiting_reason: str | None
    execution_state: str | None


class EvidenceRef(ContractModel):
    kind: Literal["artifact"]
    artifact_id: str


class ApprovalView(ContractModel):
    approval_id: str
    version: int
    status: str
    tool: str
    operation: str
    risk: str
    target: dict[str, str]
    requested_by: str
    requested_at: str
    initiative_revision: int | None
    reason: str
    decided_by: str | None = None
    decided_at: str | None = None
    task: LinkedTask | None = None
    # What the decision means for the task, from its persisted state at read time.
    effect: str
    evidence: tuple[EvidenceRef, ...] = ()
    can_decide: bool


class ApprovalList(ContractModel):
    items: tuple[ApprovalView, ...]


class ApprovalConsole:
    def __init__(
        self, access, authorization, approvals, approval_repository, workspaces, artifacts=None
    ):
        self._access, self._authorization, self._artifacts = access, authorization, artifacts
        self._service, self._repository = approvals, approval_repository
        self._workspaces = workspaces

    # -- authorization ----------------------------------------------------------------------

    def _manager(self, principal: Principal, initiative_id: str):
        """Current membership plus the approval-management permission, or refused."""
        trusted = self._access.trusted(principal, initiative_id)
        try:
            self._authorization.require(
                AuthorizationRequest(
                    principal=principal,
                    initiative_id=initiative_id,
                    action=AdminAction(AdminPermission.INITIATIVE_APPROVAL_MANAGE),
                ),
                profile=trusted.resolution.profile,
                initiative_revision=trusted.initiative_revision,
            )
        except AuthorizationDeniedError:
            raise ConsoleError("authorization_failed") from None
        return trusted

    def _load(self, initiative_id: str, approval_id: str):
        try:
            record = self._repository.get(approval_id)
        except ApprovalNotFoundError:
            raise ConsoleError("approval_not_found") from None
        # Another initiative's approval is indistinguishable from a missing one.
        if record.initiative_id != initiative_id:
            raise ConsoleError("approval_not_found")
        return record

    # -- views ------------------------------------------------------------------------------

    def _view(self, record, principal: Principal, *, can_decide: bool) -> ApprovalView:
        link = self._workspaces.repository.find_approval_link(
            record.initiative_id, record.approval_id
        )
        task = (
            self._workspaces.repository.get_task(
                record.initiative_id, link.workspace_id, link.task_id
            )
            if link
            else None
        )
        evidence: tuple[EvidenceRef, ...] = ()
        if link is not None and self._artifacts is not None:
            # Only references the reviewer may read through the artifact service's own rules.
            try:
                page = self._artifacts.list_task(
                    ListTaskItems(
                        initiative_id=record.initiative_id,
                        workspace_id=link.workspace_id,
                        task_id=link.task_id,
                    ),
                    principal,
                )
                evidence = tuple(
                    EvidenceRef(kind="artifact", artifact_id=item.artifact_id)
                    for item in page.items
                )
            except Exception:  # noqa: BLE001 - evidence the reviewer cannot read is omitted
                evidence = ()
        target = {
            key: str(value)
            for key, value in dataclasses.asdict(record.target).items()
            if value is not None
        }
        return ApprovalView(
            approval_id=record.approval_id,
            version=record.version,
            status=record.status.value,
            tool=record.tool.value,
            operation=record.operation.value,
            risk=record.risk.value,
            target=target,
            requested_by=record.principal_id,
            requested_at=record.requested_at.isoformat(),
            initiative_revision=record.initiative_revision,
            reason=(
                f"Initiative policy requires human approval for this {record.risk.value}-risk "
                f"{record.operation.value} action."
            ),
            decided_by=record.decided_by,
            decided_at=record.decided_at.isoformat() if record.decided_at else None,
            task=LinkedTask(
                task_id=task.task_id,
                workspace_id=task.workspace_id,
                title=task.title,
                state=task.state,
                waiting_reason=task.waiting_reason,
                execution_state=task.execution_state,
            )
            if task
            else None,
            effect=self._effect(record, task),
            evidence=evidence,
            can_decide=can_decide
            and record.status is ApprovalStatus.PENDING
            and record.principal_id != principal.subject_id,
        )

    @staticmethod
    def _effect(record, task) -> str:
        if task is None:
            return (
                "No task is linked to this approval. Deciding it records the decision only; "
                "the action is not run by this decision."
            )
        if record.status is ApprovalStatus.PENDING:
            return (
                f"Task '{task.title}' is {task.state}"
                + (f" ({task.waiting_reason})" if task.waiting_reason else "")
                + ". Approving permits the gated action when the task next runs; rejecting "
                "leaves it blocked. Neither starts the task."
            )
        return (
            f"Decision recorded: {record.status.value}. Task '{task.title}' is currently "
            f"{task.state}; the action runs only if the task executes it under current policy."
        )

    # -- operations -------------------------------------------------------------------------

    def list(self, request: ListApprovals, principal: Principal) -> ApprovalList:
        self._manager(principal, request.initiative_id)
        pending = self._repository.list_pending(request.initiative_id)
        return ApprovalList(
            items=tuple(self._view(record, principal, can_decide=True) for record in pending)
        )

    def get(self, request: ApprovalRef, principal: Principal) -> ApprovalView:
        trusted = self._access.trusted(principal, request.initiative_id)
        record = self._load(request.initiative_id, request.approval_id)
        admin = trusted.resolution.authorization.admin_permissions
        manager = AdminPermission.INITIATIVE_APPROVAL_MANAGE in admin
        # Reviewers and the requester may read it; other members may not.
        if not manager and record.principal_id != principal.subject_id:
            raise ConsoleError("approval_not_found")
        return self._view(record, principal, can_decide=manager)

    def approve(self, request: DecideApproval, principal: Principal) -> ApprovalView:
        return self._decide(request, principal, self._service.approve)

    def reject(self, request: DecideApproval, principal: Principal) -> ApprovalView:
        return self._decide(request, principal, self._service.reject)

    def _decide(self, request: DecideApproval, principal: Principal, action) -> ApprovalView:
        trusted = self._manager(principal, request.initiative_id)
        self._load(request.initiative_id, request.approval_id)
        profile = trusted.resolution.profile
        try:
            record = action(
                request.approval_id,
                principal,
                profile=profile,
                expected_version=request.expected_version,
            )
        except ApprovalConflictError:
            raise ConsoleError("stale_approval") from None
        except ApprovalInvalidTransitionError:
            raise ConsoleError("approval_already_decided") from None
        except ApprovalNotAuthorizedError:
            raise ConsoleError("authorization_failed") from None
        except ApprovalNotFoundError:
            raise ConsoleError("approval_not_found") from None
        except ApprovalError:
            raise ConsoleError("approval_unavailable") from None
        return self._view(record, principal, can_decide=True)
