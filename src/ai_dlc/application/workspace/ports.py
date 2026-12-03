"""Operational persistence boundary for workspaces. It never touches the knowledge store."""

from typing import Protocol

from .models import (
    ApprovalLink,
    Page,
    Session,
    SessionEvent,
    TaskRecord,
    TaskReference,
    Workspace,
)


class WorkspaceError(Exception):
    """Safe application error with a stable code; storage details are never exposed."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class WorkspaceRepository(Protocol):
    """Every method is initiative scoped. Writes are conditional; stale revisions raise
    ``WorkspaceError("stale_revision")`` and duplicates raise ``WorkspaceError("conflict")``.
    """

    # `audit` is a tuple of AuditEvent committed atomically with the change (AIDLC-66).
    def create_workspace(self, workspace: Workspace, *, audit=()) -> Workspace: ...

    def get_workspace(self, initiative_id: str, workspace_id: str) -> Workspace | None: ...

    def update_workspace(
        self, workspace: Workspace, *, expected_revision: int, audit=()
    ) -> Workspace: ...

    def list_owned(
        self,
        initiative_id: str,
        provider: str,
        principal_id: str,
        status: str,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page[Workspace]: ...

    def list_shared(
        self, initiative_id: str, status: str, *, limit: int, cursor: str | None
    ) -> Page[Workspace]: ...

    def create_session(self, session: Session) -> Session: ...

    def get_session(
        self, initiative_id: str, workspace_id: str, session_id: str
    ) -> Session | None: ...

    def update_session(self, session: Session, *, expected_revision: int) -> Session: ...

    def list_sessions(
        self, initiative_id: str, workspace_id: str, *, limit: int, cursor: str | None
    ) -> Page[Session]: ...

    def append_event(
        self, event: SessionEvent, session: Session, *, expected_revision: int
    ) -> SessionEvent:
        """Commit the event and the advanced session sequence atomically."""

    def list_events(
        self,
        initiative_id: str,
        workspace_id: str,
        session_id: str,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page[SessionEvent]: ...

    def create_task(self, task: TaskRecord, *, audit=()) -> TaskRecord: ...

    def get_task(
        self, initiative_id: str, workspace_id: str, task_id: str
    ) -> TaskRecord | None: ...

    def update_task(
        self,
        task: TaskRecord,
        *,
        expected_revision: int,
        reference: TaskReference | None = None,
    ) -> TaskRecord:
        """Conditional replace. ``reference`` is written once in the same transaction.

        The stored ``execution_revision`` may never decrease.
        """

    def list_tasks(
        self, initiative_id: str, workspace_id: str, *, limit: int, cursor: str | None
    ) -> Page[TaskRecord]: ...

    def find_task_reference(
        self, initiative_id: str, execution_id: str
    ) -> TaskReference | None: ...

    def link_approval(self, link: ApprovalLink, *, audit=()) -> ApprovalLink: ...

    def find_approval_link(self, initiative_id: str, approval_id: str) -> ApprovalLink | None: ...

    def list_approvals(
        self,
        initiative_id: str,
        workspace_id: str,
        task_id: str,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page[ApprovalLink]: ...
