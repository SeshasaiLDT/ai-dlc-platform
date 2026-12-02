"""Authorized trace retrieval for one workspace task: the UI-facing trace contract."""

from typing import Protocol

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.planning import PlanError
from ai_dlc.application.workflow.recovery_models import ExecutionRequest
from ai_dlc.application.workspace.models import Page
from ai_dlc.application.workspace.ports import WorkspaceError
from ai_dlc.application.workspace.service import Cursor, Limit, TaskRef

from .tracing import Span


class TraceStore(Protocol):
    """A SpanSink that can also be read back, one initiative and one trace at a time."""

    def record(self, span: Span) -> None: ...

    def list(
        self, initiative_id: str, trace_id: str, *, limit: int, cursor: str | None
    ) -> Page[Span]:
        """Ordered by start time."""


class TraceRequest(TaskRef):
    limit: int = Limit
    cursor: str | None = Cursor


class TraceView(ContractModel):
    schema_version: str = "1.0.0"
    trace_id: str
    correlation_id: str
    execution_id: str
    task_id: str
    execution_state: str
    spans: tuple[Span, ...]
    next_cursor: str | None = None


class TraceQueryService:
    def __init__(self, workspaces, recovery, store: TraceStore):
        self.workspaces, self.recovery, self.store = workspaces, recovery, store

    def task_trace(self, request: TraceRequest, principal) -> TraceView:
        """Only the task's creator reads its trace. The trace ID is looked up, never supplied."""
        request = TraceRequest.model_validate(request.model_dump())
        task = self.workspaces.owned_task(request, principal)
        if task.execution_id is None:
            raise WorkspaceError("execution_required")
        try:
            record = self.recovery.status(
                ExecutionRequest(execution_id=task.execution_id, initiative_id=task.initiative_id),
                principal,
            )
        except PlanError as error:
            raise WorkspaceError(error.code) from None
        try:
            page = self.store.list(
                record.initiative_id, record.trace_id, limit=request.limit, cursor=request.cursor
            )
        except WorkspaceError:
            raise
        except Exception:
            raise WorkspaceError("trace_storage_failed") from None
        return TraceView(
            trace_id=record.trace_id,
            correlation_id=record.correlation_id,
            execution_id=record.execution_id,
            task_id=task.task_id,
            execution_state=record.state,
            spans=page.items,
            next_cursor=page.next_cursor,
        )
