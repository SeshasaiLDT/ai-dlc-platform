"""Owner- and initiative-bound A2A task storage.

The SDK scopes stored tasks by ``context.user.user_name``. The host sets that to a canonical,
unambiguous encoding of the *authenticated* principal (``principal_owner``), so two callers never
share an owner scope. ``OwnedTaskStore`` adds defence in depth on top of any SDK ``TaskStore``
(in-memory or database): every persisted task is stamped with its owner and initiative, and a read,
write or delete that does not match the stamp behaves as if the task did not exist.

The stamp lives in the task's own metadata, so ownership survives service instances and shared
storage. Initiative and owner come from the host's authenticated, admitted call context, never from
a request payload.
"""

from __future__ import annotations

import json

from a2a.auth.user import User
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskStore
from a2a.types import (
    ListTasksRequest,
    ListTasksResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from google.protobuf import json_format
from google.protobuf.struct_pb2 import Struct

from ai_dlc.application.agent_harness.a2a import A2AServerAdapter
from ai_dlc.domain.identity import Principal

OWNER_KEY = "ai_dlc_owner"
INITIATIVE_KEY = "ai_dlc_initiative"


def principal_owner(principal: Principal) -> str:
    """Canonical owner scope. JSON array encoding cannot be forged by delimiters in either part."""
    return json.dumps([principal.provider, principal.subject_id], separators=(",", ":"))


class PrincipalUser(User):
    """The SDK user identity for an authenticated platform principal."""

    def __init__(self, principal: Principal) -> None:
        self.principal = principal
        self._name = principal_owner(principal)

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


def stamp_of(task: Task) -> tuple[str | None, str | None]:
    meta = json_format.MessageToDict(task.metadata) if task.HasField("metadata") else {}
    owner, initiative = meta.get(OWNER_KEY), meta.get(INITIATIVE_KEY)
    return (
        owner if isinstance(owner, str) else None,
        initiative if isinstance(initiative, str) else None,
    )


def _caller(context: ServerCallContext) -> tuple[str | None, str | None]:
    owner = context.user.user_name if context.user.is_authenticated else None
    initiative = context.state.get("initiative_id")
    return owner, initiative if isinstance(initiative, str) else None


class OwnedTaskStore(TaskStore):
    def __init__(self, inner: TaskStore) -> None:
        self._inner = inner

    async def save(self, task: Task, context: ServerCallContext) -> None:
        owner, initiative = _caller(context)
        if owner is None or initiative is None:
            raise PermissionError("an admitted principal and initiative are required")
        stored_owner, stored_initiative = stamp_of(task)
        if (stored_owner, stored_initiative) not in ((None, None), (owner, initiative)):
            raise PermissionError("task belongs to another owner or initiative")
        current = await self._inner.get(task.id, context)
        if current is not None and stamp_of(current) not in ((None, None), (owner, initiative)):
            raise PermissionError("task belongs to another owner or initiative")
        stamped = Task()
        stamped.CopyFrom(task)
        data = Struct()
        data.update(json_format.MessageToDict(stamped.metadata))
        data.update({OWNER_KEY: owner, INITIATIVE_KEY: initiative})
        stamped.metadata.CopyFrom(data)
        await self._inner.save(stamped, context)

    async def get(self, task_id: str, context: ServerCallContext) -> Task | None:
        task = await self._inner.get(task_id, context)
        if task is None:
            return None
        owner, _ = _caller(context)
        stored_owner, _ = stamp_of(task)
        return task if owner is not None and stored_owner == owner else None

    async def list(self, params: ListTasksRequest, context: ServerCallContext) -> ListTasksResponse:
        # Not exposed by the host; still owner-scoped by the inner store if reached.
        return await self._inner.list(params, context)

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        if await self.get(task_id, context) is not None:
            await self._inner.delete(task_id, context)


class _TerminalAsUpdates:
    """Turns the adapter's single terminal Task into artifact and status updates.

    The SDK ignores a second ``Task`` for an id it already holds, so once the working task has been
    persisted the result must travel as updates to that task.
    """

    def __init__(self, queue: EventQueue) -> None:
        self._queue = queue

    async def enqueue_event(self, event) -> None:
        if not isinstance(event, Task):
            await self._queue.enqueue_event(event)
            return
        for artifact in event.artifacts:
            await self._queue.enqueue_event(
                TaskArtifactUpdateEvent(
                    task_id=event.id,
                    context_id=event.context_id,
                    artifact=artifact,
                    last_chunk=True,
                )
            )
        await self._queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=event.id, context_id=event.context_id, status=event.status
            )
        )


class HostedA2AExecutor(A2AServerAdapter):
    """The harness adapter, made cancellable through the SDK.

    It persists the task as ``working`` before any work starts, so the SDK holds a real,
    owner-stamped task that cancellation can find, and it reports ``canceled`` when asked.
    Requesting cancellation is not proof that external side effects stopped.
    """

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        trusted = self._trusted_context(context)
        await event_queue.enqueue_event(
            Task(
                id=trusted.task_id,
                context_id=trusted.session_id,
                status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
            )
        )
        await super().execute(context, _TerminalAsUpdates(event_queue))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await super().cancel(context, event_queue)
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=context.task_id,
                context_id=context.context_id,
                status=TaskStatus(state=TaskState.TASK_STATE_CANCELED),
            )
        )
