"""Durable task execution state (AIDLC-62).

This service adds no execution engine. It links a workspace task to the existing
PlanningService and RecoveryService and projects the authoritative ExecutionRecord onto
the task. Plan lineage reuses the task ID as request and correlation ID, so one identifier
follows the work from the workspace through planning, recovery and delegation.
"""

from datetime import UTC, datetime
from typing import Literal

from pydantic import Field, JsonValue

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.planning import PlanError, PlanningRequest, PlanStep
from ai_dlc.application.workflow.recovery_models import (
    ExecutionRecord,
    ExecutionRequest,
    StartExecution,
    public_execution,
)
from ai_dlc.application.workflow.recovery_rules import RETRY_PERMITTED, retry_decision
from ai_dlc.domain.approval import ApprovalStatus

from .models import TASK_TRANSITIONS, TaskRecord, TaskReference, TaskState, WaitingReason
from .ports import WorkspaceError
from .service import TaskRef, WorkspaceService


class SubmitPlan(TaskRef):
    steps: tuple[PlanStep, ...] = Field(min_length=1, max_length=64)


class TaskView(ContractModel):
    """A task with the persisted execution it projects. Fencing tokens are never included."""

    task: TaskRecord
    execution: dict[str, JsonValue] | None = None
    view: Literal["owner", "reader"] = "owner"


def derive_task_state(
    record: ExecutionRecord | None,
    *,
    now: datetime | None = None,
    policy=None,
    max_delegations: int | None = None,
) -> tuple[TaskState, WaitingReason | None]:
    """Map the existing execution states onto running/waiting/failed/cancelled/completed.

    `now`, `policy` (the trusted RetryPolicy in force) and `max_delegations` are needed
    only to decide whether a failed step may still be retried; that decision is
    `recovery_rules.retry_decision`, the rule dispatch itself uses.
    """
    if record is None:
        return "waiting", "not_started"
    if record.state == "succeeded":
        return "completed", None
    if record.state == "cancelled":
        return "cancelled", None
    if record.cancel_requested:
        return "waiting", "cancellation_pending"
    if record.state == "queued":
        return "waiting", "queued"
    if record.state == "active":
        return "running", None
    if record.state == "uncertain":
        # Remote work whose outcome is unknown is never redispatched; it waits for
        # reconciliation by a later resume.
        return "waiting", "reconciliation_required"
    if any(step.state == "uncertain" for step in record.steps):
        # Never reported as failed because a local deadline passed: the remote outcome
        # is still unknown.
        return "waiting", "reconciliation_required"
    for step in record.steps:
        # A past attempt's `retry_eligible` flag is history. The task waits only while
        # another attempt is actually permitted under the effective deadline, attempt
        # limit, delegation budget and retry policy.
        if step.state != "failed" or not step.attempts or not step.attempts[-1].retry_eligible:
            continue
        if now is None or policy is None or max_delegations is None:
            raise TypeError("clock, retry policy and delegation budget are required")
        decision = retry_decision(
            record, step, now=now, policy=policy, max_delegations=max_delegations
        )
        if decision in RETRY_PERMITTED:
            return "waiting", "retry_backoff"
    return "failed", None


class TaskExecutionService:
    def __init__(
        self,
        workspaces: WorkspaceService,
        planning,
        recovery,
        *,
        clock=lambda: datetime.now(UTC),
    ):
        self.workspaces, self.planning, self.recovery, self.clock = (
            workspaces,
            planning,
            recovery,
            clock,
        )

    @staticmethod
    def _key(task: TaskRecord) -> str:
        # Stable per task: a repeated submission or start reaches the same plan/execution.
        return f"task.{task.task_id}"

    def _control(self, task: TaskRecord) -> ExecutionRequest:
        return ExecutionRequest(execution_id=task.execution_id, initiative_id=task.initiative_id)

    def _write(self, task: TaskRecord, changes: dict, *, reference=None, **audit) -> TaskRecord:
        updated = TaskRecord.model_validate(
            {
                **task.model_dump(),
                **changes,
                "updated_at": self.clock().astimezone(UTC),
                "revision": task.revision + 1,
            }
        )
        return self.workspaces.repository.update_task(
            updated, expected_revision=task.revision, reference=reference, **audit
        )

    def _reload(self, task: TaskRecord) -> TaskRecord:
        current = self.workspaces.repository.get_task(
            task.initiative_id, task.workspace_id, task.task_id
        )
        if current is None:
            raise WorkspaceError("task_not_found")
        return current

    def project(self, task: TaskRecord, record: ExecutionRecord) -> TaskRecord:
        """Copy the authoritative execution state onto the task. Monotonic and validated."""
        if record.execution_id != task.execution_id or record.initiative_id != task.initiative_id:
            raise WorkspaceError("conflict")
        state, reason = self.derive(record)
        for _ in range(4):
            if record.revision < task.execution_revision:
                return task  # a newer execution revision is already projected
            if record.revision == task.execution_revision and (
                task.state,
                task.waiting_reason,
            ) == (state, reason):
                return task
            # Same revision, different projection: time passed (a retry window or the
            # execution deadline expired) or the policy in force was tightened.
            if state not in TASK_TRANSITIONS[task.state]:
                raise WorkspaceError("invalid_transition")
            try:
                return self._write(
                    task,
                    {
                        "state": state,
                        "waiting_reason": reason,
                        "execution_state": record.state,
                        "execution_revision": record.revision,
                    },
                )
            except WorkspaceError as error:
                if error.code != "stale_revision":
                    raise
                task = self._reload(task)
        raise WorkspaceError("stale_revision")

    def derive(self, record: ExecutionRecord) -> tuple[TaskState, WaitingReason | None]:
        """Project with the injected clock and the same policy and limits dispatch uses."""
        max_delegations = None
        if record.state in {"failed", "partial"}:
            plan = self.planning.repository.get(record.plan_id, initiative_id=record.initiative_id)
            max_delegations = min(plan.limits.max_delegations, self.planning.limits.max_delegations)
        return derive_task_state(
            record,
            now=self.clock().astimezone(UTC),
            policy=self.recovery.policy,
            max_delegations=max_delegations,
        )

    def _view(self, task: TaskRecord, record: ExecutionRecord | None) -> TaskView:
        if record is None:
            return TaskView(task=task)
        return TaskView(task=self.project(task, record), execution=public_execution(record))

    # -- operations -----------------------------------------------------------------------

    def submit_plan(self, request: SubmitPlan, principal) -> TaskView:
        """Accept the task's plan through PlanningService and link it once."""
        request = SubmitPlan.model_validate(request.model_dump())
        task = self.workspaces.owned_task(request, principal)
        _, trusted = self.workspaces.workspace_for(request, principal, write=True)
        # Identical resubmission returns the original plan; a different one is plan_conflict.
        plan = self.planning.accept(
            PlanningRequest(
                initiative_id=task.initiative_id,
                request_id=task.task_id,
                correlation_id=task.task_id,
                steps=request.steps,
            ),
            principal,
        )
        if task.plan_id is None:
            task = self._write(
                task,
                {"plan_id": plan.plan_id, "plan_initiative_revision": trusted.initiative_revision},
                **self.workspaces.audited(
                    principal,
                    trusted,
                    "task.plan_accepted",
                    "task",
                    task.task_id,
                    details={"plan_id": plan.plan_id, "steps": len(request.steps)},
                    correlation_id=task.task_id,
                ),
            )
        elif task.plan_id != plan.plan_id:
            raise WorkspaceError("conflict")
        return TaskView(task=task)

    def start(self, request: TaskRef, principal) -> TaskView:
        """Admit the execution durably and link it before anything can be dispatched."""
        request = TaskRef.model_validate(request.model_dump())
        task = self.workspaces.owned_task(request, principal)
        _, trusted = self.workspaces.workspace_for(request, principal, write=True)
        if task.plan_id is None:
            raise WorkspaceError("plan_required")
        record = self.recovery.start(
            StartExecution(
                plan_id=task.plan_id,
                initiative_id=task.initiative_id,
                idempotency_key=self._key(task),
            ),
            principal,
        )
        if task.execution_id is None:
            # Admission committed first. If this link write is lost, repeating `start`
            # reaches the same execution through the idempotency key and links it then.
            task = self._write(
                task,
                {
                    "execution_id": record.execution_id,
                    "execution_initiative_revision": trusted.initiative_revision,
                    "state": "waiting",
                    "waiting_reason": "queued",
                    "execution_state": record.state,
                },
                reference=TaskReference(
                    initiative_id=task.initiative_id,
                    workspace_id=task.workspace_id,
                    task_id=task.task_id,
                    execution_id=record.execution_id,
                ),
            )
        elif task.execution_id != record.execution_id:
            raise WorkspaceError("conflict")
        return self._view(task, record)

    def status(self, request: TaskRef, principal) -> TaskView:
        """Readers see the task projection; only the owner sees execution detail."""
        request = TaskRef.model_validate(request.model_dump())
        task = self.workspaces.get_task(request, principal)
        if (task.principal_id, task.provider) != (principal.subject_id, principal.provider):
            if task.execution_id is not None and task.waiting_reason == "retry_backoff":
                # "Waiting for retry" depends on the clock. Refresh the projection from the
                # persisted execution so a reader is not shown a retry that can no longer
                # happen. Execution detail stays owner-only.
                task = self.project(
                    task,
                    self.recovery.repository.get(
                        task.execution_id, initiative_id=task.initiative_id
                    ),
                )
            return TaskView(task=task, view="reader")
        if task.execution_id is None:
            return TaskView(task=self._approval_wait(task))
        return self._view(task, self.recovery.status(self._control(task), principal))

    def _approval_wait(self, task: TaskRecord) -> TaskRecord:
        """Before admission, a pending linked approval is why the task is waiting."""
        approvals = self.workspaces.approvals
        if approvals is None:
            return task
        links = self.workspaces.repository.list_approvals(
            task.initiative_id, task.workspace_id, task.task_id, limit=100, cursor=None
        )
        pending = False
        for link in links.items:
            try:
                approval = approvals.get(link.approval_id)
            except Exception:
                continue  # an unreadable approval is not evidence of a pending one
            if (
                approval.initiative_id == task.initiative_id
                and approval.status is ApprovalStatus.PENDING
            ):
                pending = True
        reason = "approval_pending" if pending else "not_started"
        if reason == task.waiting_reason:
            return task
        try:
            return self._write(task, {"waiting_reason": reason})
        except WorkspaceError as error:
            if error.code != "stale_revision":
                raise
            return self._reload(task)

    def _linked(self, request: TaskRef, principal) -> TaskRecord:
        request = TaskRef.model_validate(request.model_dump())
        task = self.workspaces.owned_task(request, principal)
        if task.execution_id is None:
            raise WorkspaceError("execution_required")
        return task

    async def resume(self, request: TaskRef, principal) -> TaskView:
        """One bounded RecoveryService pass, driven only by persisted state."""
        task = self._linked(request, principal)
        try:
            record = await self.recovery.resume(self._control(task), principal)
        except PlanError as error:
            if error.code != "execution_busy":
                raise
            # Another worker holds the lease: report what is persisted, do not compete.
            record = self.recovery.status(self._control(task), principal)
        return self._view(self._reload(task), record)

    async def cancel(self, request: TaskRef, principal) -> TaskView:
        task = self._linked(request, principal)
        record = await self.recovery.cancel(self._control(task), principal)
        return self._view(self._reload(task), record)
