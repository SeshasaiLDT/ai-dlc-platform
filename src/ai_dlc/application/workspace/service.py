"""Authorized workspace lifecycle and task history (AIDLC-61).

Identity comes from the authenticated principal and the trusted context resolver. Request
fields select records; they never grant access. A workspace the caller may not see is
reported exactly like a missing one.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import Field

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.authorization import AdminAction, AuthorizationRequest
from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection
from ai_dlc.application.planning.models import Identifier
from ai_dlc.domain.identity import AdminPermission, Principal

from .models import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    ApprovalLink,
    Page,
    Session,
    SessionEvent,
    TaskRecord,
    Workspace,
    WorkspaceView,
    new_sortable_id,
)
from .ports import WorkspaceError, WorkspaceRepository

Limit = Field(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE, strict=True)
Cursor = Field(default=None, min_length=1, max_length=4096)


class CreateWorkspace(ContractModel):
    initiative_id: Identifier
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2000)
    visibility: Literal["private", "initiative"] = "private"


class ListWorkspaces(ContractModel):
    initiative_id: Identifier
    scope: Literal["mine", "initiative"] = "mine"
    status: Literal["active", "archived"] = "active"
    limit: int = Limit
    cursor: str | None = Cursor


class WorkspaceRef(ContractModel):
    initiative_id: Identifier
    workspace_id: Identifier


class UpdateWorkspace(WorkspaceRef):
    expected_revision: int = Field(ge=1, strict=True)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    visibility: Literal["private", "initiative"] | None = None


class ArchiveWorkspace(WorkspaceRef):
    expected_revision: int = Field(ge=1, strict=True)


class ListWorkspaceItems(WorkspaceRef):
    limit: int = Limit
    cursor: str | None = Cursor


class StartSession(WorkspaceRef):
    title: str = Field(default="", max_length=120)


class SessionRef(WorkspaceRef):
    session_id: Identifier


class EndSession(SessionRef):
    expected_revision: int = Field(ge=1, strict=True)


class AppendSessionEvent(SessionRef):
    kind: Literal["user_message", "assistant_message", "note"]
    text: str = Field(default="", max_length=8192)
    task_id: Identifier | None = None
    artifact_id: Identifier | None = None


class ListSessionEvents(SessionRef):
    limit: int = Limit
    cursor: str | None = Cursor


class CreateTask(WorkspaceRef):
    title: str = Field(min_length=1, max_length=200)
    session_id: Identifier | None = None


class TaskRef(WorkspaceRef):
    task_id: Identifier


class LinkApproval(TaskRef):
    approval_id: str = Field(min_length=1, max_length=128)


class ListTaskItems(TaskRef):
    limit: int = Limit
    cursor: str | None = Cursor


class WorkspaceService:
    def __init__(
        self,
        contexts,
        authorization,
        repository: WorkspaceRepository,
        *,
        approvals=None,
        environment: str = "runtime",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        id_factory: Callable[[datetime], str] = new_sortable_id,
        audit=None,
    ):
        # With an AuditTrail, every state change below carries an audit event that the
        # repository commits in the same transaction as the change.
        self.audit = audit
        self.contexts, self.authorization, self.repository = contexts, authorization, repository
        self.approvals, self.environment = approvals, environment
        self.clock, self.id_factory = clock, id_factory

    # -- trust boundary -------------------------------------------------------------------

    def trusted(self, principal: Principal, initiative_id: str, correlation_id: str | None = None):
        """Active initiative and enabled membership, resolved now; never from the request."""
        if not isinstance(principal, Principal):
            raise WorkspaceError("authorization_failed")
        try:
            return self.contexts.resolve(
                AuthenticatedRuntimeSelection(
                    principal, initiative_id, self.environment, correlation_id or uuid4().hex
                )
            )
        except Exception:
            raise WorkspaceError("authorization_failed") from None

    def audited(
        self,
        principal: Principal,
        trusted,
        action: str,
        target_type: str,
        target_id: str,
        *,
        details=None,
        correlation_id: str | None = None,
        **lineage,
    ) -> dict:
        """Repository keyword arguments carrying the audit event for one state change."""
        if self.audit is None:
            return {}
        from ai_dlc.application.audit.models import Actor

        return {
            "audit": (
                self.audit.event(
                    actor=Actor.user(principal),
                    action=action,
                    target_type=target_type,
                    target_id=target_id,
                    initiative_id=trusted.resolution.authorization.initiative_id,
                    result="success",
                    correlation_id=correlation_id or trusted.resolution.correlation_id,
                    initiative_revision=trusted.initiative_revision,
                    details=details,
                    **lineage,
                ),
            )
        }

    @staticmethod
    def _owns(record, principal: Principal) -> bool:
        return (record.owner_id, record.owner_provider) == (
            principal.subject_id,
            principal.provider,
        )

    def workspace_for(self, request: WorkspaceRef, principal: Principal, *, write: bool = False):
        """Authorize, then load. Returns (workspace, trusted context)."""
        trusted = self.trusted(principal, request.initiative_id)
        workspace = self.repository.get_workspace(request.initiative_id, request.workspace_id)
        if workspace is None or (
            workspace.visibility != "initiative" and not self._owns(workspace, principal)
        ):
            raise WorkspaceError("workspace_not_found")
        if write and workspace.status != "active":
            raise WorkspaceError("workspace_archived")
        return workspace, trusted

    def _now(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None:
            raise ValueError("workspace clock must be timezone-aware")
        return now.astimezone(UTC)

    # -- workspaces -----------------------------------------------------------------------

    def create(self, request: CreateWorkspace, principal: Principal) -> Workspace:
        request = CreateWorkspace.model_validate(request.model_dump())
        trusted = self.trusted(principal, request.initiative_id)
        # A workspace hosts tasks: a member with no capability grant has nothing to run in it.
        if not trusted.resolution.authorization.capabilities:
            raise WorkspaceError("authorization_failed")
        now = self._now()
        workspace = Workspace(
            workspace_id=self.id_factory(now),
            initiative_id=request.initiative_id,
            name=request.name,
            description=request.description,
            visibility=request.visibility,
            owner_id=principal.subject_id,
            owner_provider=principal.provider,
            initiative_revision=trusted.initiative_revision,
            created_at=now,
            updated_at=now,
        )
        return self.repository.create_workspace(
            workspace,
            **self.audited(
                principal,
                trusted,
                "workspace.created",
                "workspace",
                workspace.workspace_id,
                details={"visibility": workspace.visibility},
            ),
        )

    def list(self, request: ListWorkspaces, principal: Principal) -> Page[Workspace]:
        request = ListWorkspaces.model_validate(request.model_dump())
        self.trusted(principal, request.initiative_id)
        if request.scope == "mine":
            page = self.repository.list_owned(
                request.initiative_id,
                principal.provider,
                principal.subject_id,
                request.status,
                limit=request.limit,
                cursor=request.cursor,
            )
        else:
            page = self.repository.list_shared(
                request.initiative_id, request.status, limit=request.limit, cursor=request.cursor
            )
        # The repository returns authoritative records. Whatever it returns, metadata the
        # caller could not open directly is never listed.
        return Page[Workspace](
            items=tuple(
                workspace
                for workspace in page.items
                if workspace.initiative_id == request.initiative_id
                and workspace.status == request.status
                and (
                    self._owns(workspace, principal)
                    if request.scope == "mine"
                    else workspace.visibility == "initiative"
                )
            ),
            next_cursor=page.next_cursor,
        )

    def open(self, request: WorkspaceRef, principal: Principal) -> WorkspaceView:
        workspace, _ = self.workspace_for(request, principal)
        page = dict(limit=DEFAULT_PAGE_SIZE, cursor=None)
        return WorkspaceView(
            workspace=workspace,
            tasks=self.repository.list_tasks(
                workspace.initiative_id, workspace.workspace_id, **page
            ),
            sessions=self.repository.list_sessions(
                workspace.initiative_id, workspace.workspace_id, **page
            ),
        )

    def update(self, request: UpdateWorkspace, principal: Principal) -> Workspace:
        request = UpdateWorkspace.model_validate(request.model_dump())
        workspace, trusted = self.workspace_for(request, principal, write=True)
        if not self._owns(workspace, principal):
            raise WorkspaceError("authorization_failed")
        if workspace.revision != request.expected_revision:
            raise WorkspaceError("stale_revision")
        changes = {
            name: value
            for name in ("name", "description", "visibility")
            if (value := getattr(request, name)) is not None
        }
        updated = Workspace.model_validate(
            {
                **workspace.model_dump(),
                **changes,
                "updated_at": self._now(),
                "revision": workspace.revision + 1,
            }
        )
        return self.repository.update_workspace(
            updated,
            expected_revision=request.expected_revision,
            **self.audited(
                principal,
                trusted,
                "workspace.updated",
                "workspace",
                workspace.workspace_id,
                # Which fields changed, and the visibility; never the free-text values.
                details={"changed": sorted(changes), "visibility": updated.visibility},
            ),
        )

    def archive(self, request: ArchiveWorkspace, principal: Principal) -> Workspace:
        request = ArchiveWorkspace.model_validate(request.model_dump())
        workspace, trusted = self.workspace_for(request, principal)
        if not self._owns(workspace, principal):
            # Initiative administrators may archive shared workspaces; the decision is audited.
            try:
                self.authorization.require(
                    AuthorizationRequest(
                        principal,
                        request.initiative_id,
                        AdminAction(AdminPermission.INITIATIVE_POLICY_MANAGE),
                    ),
                    profile=trusted.resolution.profile,
                    initiative_revision=trusted.initiative_revision,
                )
            except Exception:
                raise WorkspaceError("authorization_failed") from None
        if workspace.status == "archived":
            return workspace
        if workspace.revision != request.expected_revision:
            raise WorkspaceError("stale_revision")
        now = self._now()
        return self.repository.update_workspace(
            workspace.model_copy(
                update={
                    "status": "archived",
                    "archived_at": now,
                    "updated_at": now,
                    "revision": workspace.revision + 1,
                }
            ),
            expected_revision=request.expected_revision,
            **self.audited(
                principal,
                trusted,
                "workspace.archived",
                "workspace",
                workspace.workspace_id,
                details={"by_owner": self._owns(workspace, principal)},
            ),
        )

    # -- sessions -------------------------------------------------------------------------

    def start_session(self, request: StartSession, principal: Principal) -> Session:
        request = StartSession.model_validate(request.model_dump())
        workspace, _ = self.workspace_for(request, principal, write=True)
        now = self._now()
        return self.repository.create_session(
            Session(
                session_id=self.id_factory(now),
                workspace_id=workspace.workspace_id,
                initiative_id=workspace.initiative_id,
                principal_id=principal.subject_id,
                provider=principal.provider,
                title=request.title,
                started_at=now,
            )
        )

    def _session(self, request: SessionRef, principal: Principal, *, write: bool = False):
        workspace, _ = self.workspace_for(request, principal, write=write)
        session = self.repository.get_session(
            workspace.initiative_id, workspace.workspace_id, request.session_id
        )
        if session is None:
            raise WorkspaceError("session_not_found")
        if write and (session.principal_id, session.provider) != (
            principal.subject_id,
            principal.provider,
        ):
            raise WorkspaceError("authorization_failed")
        return session

    def end_session(self, request: EndSession, principal: Principal) -> Session:
        request = EndSession.model_validate(request.model_dump())
        session = self._session(request, principal, write=True)
        if session.status == "ended":
            return session
        if session.revision != request.expected_revision:
            raise WorkspaceError("stale_revision")
        return self.repository.update_session(
            session.model_copy(
                update={
                    "status": "ended",
                    "ended_at": self._now(),
                    "revision": session.revision + 1,
                }
            ),
            expected_revision=request.expected_revision,
        )

    def append_event(self, request: AppendSessionEvent, principal: Principal) -> SessionEvent:
        request = AppendSessionEvent.model_validate(request.model_dump())
        for _ in range(4):  # concurrent appenders race on the sequence; the loser re-reads
            session = self._session(request, principal, write=True)
            if session.status != "active":
                raise WorkspaceError("session_ended")
            event = SessionEvent(
                session_id=session.session_id,
                workspace_id=session.workspace_id,
                initiative_id=session.initiative_id,
                sequence=session.next_sequence,
                kind=request.kind,
                text=request.text,
                task_id=request.task_id,
                artifact_id=request.artifact_id,
                principal_id=principal.subject_id,
                created_at=self._now(),
            )
            advanced = session.model_copy(
                update={
                    "next_sequence": session.next_sequence + 1,
                    "revision": session.revision + 1,
                }
            )
            try:
                return self.repository.append_event(
                    event, advanced, expected_revision=session.revision
                )
            except WorkspaceError as error:
                if error.code != "stale_revision":
                    raise
        raise WorkspaceError("stale_revision")

    def list_sessions(self, request: ListWorkspaceItems, principal: Principal) -> Page[Session]:
        request = ListWorkspaceItems.model_validate(request.model_dump())
        workspace, _ = self.workspace_for(request, principal)
        return self.repository.list_sessions(
            workspace.initiative_id,
            workspace.workspace_id,
            limit=request.limit,
            cursor=request.cursor,
        )

    def list_events(self, request: ListSessionEvents, principal: Principal) -> Page[SessionEvent]:
        request = ListSessionEvents.model_validate(request.model_dump())
        session = self._session(request, principal)
        return self.repository.list_events(
            session.initiative_id,
            session.workspace_id,
            session.session_id,
            limit=request.limit,
            cursor=request.cursor,
        )

    # -- tasks ----------------------------------------------------------------------------

    def create_task(self, request: CreateTask, principal: Principal) -> TaskRecord:
        request = CreateTask.model_validate(request.model_dump())
        workspace, trusted = self.workspace_for(request, principal, write=True)
        if not trusted.resolution.authorization.capabilities:
            raise WorkspaceError("authorization_failed")
        if request.session_id is not None and (
            self.repository.get_session(
                workspace.initiative_id, workspace.workspace_id, request.session_id
            )
            is None
        ):
            raise WorkspaceError("session_not_found")
        now = self._now()
        task = TaskRecord(
            task_id=self.id_factory(now),
            workspace_id=workspace.workspace_id,
            initiative_id=workspace.initiative_id,
            session_id=request.session_id,
            title=request.title,
            principal_id=principal.subject_id,
            provider=principal.provider,
            created_at=now,
            updated_at=now,
            initiative_revision=trusted.initiative_revision,
        )
        return self.repository.create_task(
            task,
            **self.audited(
                principal,
                trusted,
                "task.created",
                "task",
                task.task_id,
                details={"workspace_id": task.workspace_id},
                correlation_id=task.task_id,
            ),
        )

    def get_task(self, request: TaskRef, principal: Principal) -> TaskRecord:
        request = type(request).model_validate(request.model_dump())
        workspace, _ = self.workspace_for(request, principal)
        task = self.repository.get_task(
            workspace.initiative_id, workspace.workspace_id, request.task_id
        )
        if task is None:
            raise WorkspaceError("task_not_found")
        return task

    def list_tasks(self, request: ListWorkspaceItems, principal: Principal) -> Page[TaskRecord]:
        request = ListWorkspaceItems.model_validate(request.model_dump())
        workspace, _ = self.workspace_for(request, principal)
        return self.repository.list_tasks(
            workspace.initiative_id,
            workspace.workspace_id,
            limit=request.limit,
            cursor=request.cursor,
        )

    def owned_task(self, request: TaskRef, principal: Principal) -> TaskRecord:
        """Only the task's creator may change it or drive its execution."""
        task = self.get_task(request, principal)
        if (task.principal_id, task.provider) != (principal.subject_id, principal.provider):
            raise WorkspaceError("authorization_failed")
        return task

    def link_approval(self, request: LinkApproval, principal: Principal) -> ApprovalLink:
        """Record a stable relationship to an existing approval of the same initiative."""
        request = LinkApproval.model_validate(request.model_dump())
        task = self.owned_task(request, principal)
        if self.approvals is None:
            raise WorkspaceError("approvals_not_configured")
        try:
            approval = self.approvals.get(request.approval_id)
        except Exception:
            raise WorkspaceError("approval_not_found") from None
        # An approval from another initiative is indistinguishable from a missing one.
        if approval.initiative_id != task.initiative_id:
            raise WorkspaceError("approval_not_found")
        return self.repository.link_approval(
            ApprovalLink(
                approval_id=approval.approval_id,
                task_id=task.task_id,
                workspace_id=task.workspace_id,
                initiative_id=task.initiative_id,
                linked_by=principal.subject_id,
                linked_at=self._now(),
            ),
            **self.audited(
                principal,
                self.trusted(principal, task.initiative_id),
                "task.approval_linked",
                "task",
                task.task_id,
                details={"approval_id": approval.approval_id},
                correlation_id=task.task_id,
            ),
        )

    def list_approvals(self, request: ListTaskItems, principal: Principal) -> Page[ApprovalLink]:
        request = ListTaskItems.model_validate(request.model_dump())
        task = self.get_task(request, principal)
        return self.repository.list_approvals(
            task.initiative_id,
            task.workspace_id,
            task.task_id,
            limit=request.limit,
            cursor=request.cursor,
        )
