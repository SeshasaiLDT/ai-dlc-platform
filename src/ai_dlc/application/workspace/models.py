"""Operational workspace, session and task records (AIDLC-60).

Plans and executions keep their existing contracts; a task only references them by ID.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.planning.models import Identifier

TaskState = Literal["waiting", "running", "failed", "cancelled", "completed"]
WaitingReason = Literal[
    "not_started",
    "approval_pending",
    "queued",
    "retry_backoff",
    "reconciliation_required",
    "cancellation_pending",
]
MAX_EVENT_TEXT_BYTES = 8192
MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 25

# The projection may only move along these edges; the execution record stays authoritative.
TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "waiting": frozenset({"waiting", "running", "failed", "cancelled", "completed"}),
    "running": frozenset({"running", "waiting", "failed", "cancelled", "completed"}),
    "failed": frozenset({"failed", "waiting", "running", "cancelled", "completed"}),
    "cancelled": frozenset({"cancelled"}),
    "completed": frozenset({"completed"}),
}


def new_sortable_id(now: datetime) -> str:
    """32 hex characters ordered by creation time, so key-prefix queries are chronological."""
    if now.tzinfo is None:
        raise ValueError("aware clock required")
    return f"{int(now.timestamp() * 1000):012x}{uuid4().hex[:20]}"


def _aware(*instants: datetime | None) -> None:
    if any(item is not None and item.tzinfo is None for item in instants):
        raise ValueError("aware timestamps required")


class Workspace(ContractModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    workspace_id: Identifier
    initiative_id: Identifier
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2000)
    owner_id: str = Field(min_length=1)
    owner_provider: str = Field(min_length=1)
    visibility: Literal["private", "initiative"] = "private"
    status: Literal["active", "archived"] = "active"
    # Revision observed at creation; informational, never a permission lease.
    initiative_revision: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None = None
    revision: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def valid(self):
        _aware(self.created_at, self.updated_at, self.archived_at)
        if not self.name.strip():
            raise ValueError("workspace name must be nonblank")
        if (self.status == "archived") != (self.archived_at is not None):
            raise ValueError("archived workspaces carry an archive time")
        return self


class Session(ContractModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    session_id: Identifier
    workspace_id: Identifier
    initiative_id: Identifier
    principal_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    title: str = Field(default="", max_length=120)
    status: Literal["active", "ended"] = "active"
    started_at: datetime
    ended_at: datetime | None = None
    next_sequence: int = Field(default=1, ge=1)
    revision: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def valid(self):
        _aware(self.started_at, self.ended_at)
        if (self.status == "ended") != (self.ended_at is not None):
            raise ValueError("ended sessions carry an end time")
        return self


class SessionEvent(ContractModel):
    """Bounded conversation history. Larger content must be an artifact reference."""

    session_id: Identifier
    workspace_id: Identifier
    initiative_id: Identifier
    sequence: int = Field(ge=1)
    kind: Literal["user_message", "assistant_message", "task_created", "note"]
    text: str = ""
    task_id: Identifier | None = None
    artifact_id: Identifier | None = None
    principal_id: str = Field(min_length=1)
    created_at: datetime

    @model_validator(mode="after")
    def valid(self):
        _aware(self.created_at)
        if len(self.text.encode()) > MAX_EVENT_TEXT_BYTES:
            raise ValueError("session event text exceeds 8 KiB; store an artifact instead")
        return self


class TaskRecord(ContractModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    task_id: Identifier
    workspace_id: Identifier
    initiative_id: Identifier
    session_id: Identifier | None = None
    title: str = Field(min_length=1, max_length=200)
    principal_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    created_at: datetime
    updated_at: datetime
    # Pinned for reproducibility/audit; authorization is always re-resolved.
    initiative_revision: int = Field(ge=1)
    plan_id: Identifier | None = None
    plan_initiative_revision: int | None = Field(default=None, ge=1)
    execution_id: Identifier | None = None
    execution_initiative_revision: int | None = Field(default=None, ge=1)
    state: TaskState = "waiting"
    waiting_reason: WaitingReason | None = "not_started"
    execution_state: str | None = None
    # Monotonic: the last execution revision projected onto this task.
    execution_revision: int = Field(default=0, ge=0)
    revision: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def valid(self):
        _aware(self.created_at, self.updated_at)
        if (self.state == "waiting") != (self.waiting_reason is not None):
            raise ValueError("exactly waiting tasks carry a waiting reason")
        if self.execution_id is not None and self.plan_id is None:
            raise ValueError("an execution requires its accepted plan")
        if (self.plan_id is None) != (self.plan_initiative_revision is None) or (
            self.execution_id is None
        ) != (self.execution_initiative_revision is None):
            raise ValueError("linked plans/executions pin the revision they were linked under")
        return self


class ApprovalLink(ContractModel):
    """Stable relationship to an existing AIDLC-29 approval; the approval is not copied."""

    approval_id: str = Field(min_length=1)
    task_id: Identifier
    workspace_id: Identifier
    initiative_id: Identifier
    linked_by: str = Field(min_length=1)
    linked_at: datetime


class ArtifactLink(ContractModel):
    """Workspace-side pointer to artifact metadata held in the artifact registry."""

    artifact_id: Identifier
    workspace_id: Identifier
    initiative_id: Identifier
    task_id: Identifier | None = None
    kind: str = Field(min_length=1)
    created_at: datetime
    # Copied from the artifact so a listing can withhold restricted entries without a lookup.
    sensitivity: Literal["standard", "restricted"] = "standard"
    created_by: str | None = None
    created_provider: str | None = None


class TaskReference(ContractModel):
    """Reverse lookup from an execution to the workspace task that owns it."""

    initiative_id: Identifier
    workspace_id: Identifier
    task_id: Identifier
    execution_id: Identifier


class Page[T](ContractModel):
    items: tuple[T, ...]
    next_cursor: str | None = None


class WorkspaceView(ContractModel):
    """What `open` returns: the workspace and the first page of its history."""

    workspace: Workspace
    tasks: Page[TaskRecord]
    sessions: Page[Session]
