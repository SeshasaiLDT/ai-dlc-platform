"""DynamoDB workspace repository (AIDLC-61): conditional writes on the operational table."""

from ai_dlc.adapters.audit.dynamodb import audit_operations
from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.schema import GSI1, GSI2
from ai_dlc.adapters.dynamodb.table import (
    ConditionFailed,
    InvalidCursor,
    OperationalTable,
    StoreUnavailable,
    TransactionRejected,
)
from ai_dlc.application.workspace.models import (
    ApprovalLink,
    Page,
    Session,
    SessionEvent,
    TaskRecord,
    TaskReference,
    Workspace,
)
from ai_dlc.application.workspace.ports import WorkspaceError


def _guard(operation):
    """Translate storage outcomes into stable application codes; never leak AWS detail."""

    def wrapped(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except WorkspaceError:
            raise
        except InvalidCursor:
            raise WorkspaceError("invalid_cursor") from None
        except (StoreUnavailable, ValueError):
            raise WorkspaceError("workspace_storage_failed") from None

    return wrapped


# Index pages examined per listing call while filling one page of current results.
_LISTING_ROUNDS = 4


class DynamoDbWorkspaceRepository:
    def __init__(self, client, table_name: str):
        self._table = OperationalTable(client, table_name)

    @staticmethod
    def _item(pk, sk, entity, model, **extra):
        return {
            "pk": pk,
            "sk": sk,
            "entity": entity,
            "initiative_id": model.initiative_id,
            "doc": model.model_dump_json(),
            **extra,
        }

    def _workspace_item(self, workspace: Workspace) -> dict:
        shared = workspace.visibility == "initiative"
        return self._item(
            keys.workspace_pk(workspace.initiative_id, workspace.workspace_id),
            keys.META,
            "workspace",
            workspace,
            revision=workspace.revision,
            status=workspace.status,
            gsi1pk=keys.shared_workspaces_gsi1pk(workspace.initiative_id, workspace.status)
            if shared
            else None,
            gsi1sk=workspace.workspace_id if shared else None,
            gsi2pk=keys.owner_gsi2pk(
                workspace.initiative_id, workspace.owner_provider, workspace.owner_id
            ),
            gsi2sk=keys.owner_workspace_gsi2sk(workspace.status, workspace.workspace_id),
        )

    def _load(self, model, pk, sk):
        item = self._table.get(pk, sk)
        return model.model_validate_json(item["doc"]) if item else None

    def _page(self, model, partition, *, limit, cursor, **query):
        items, token = self._table.query(
            partition, limit=limit, cursor=cursor, newest_first=True, **query
        )
        return Page[model](
            items=tuple(model.model_validate_json(item["doc"]) for item in items),
            next_cursor=token,
        )

    def _write(self, item: dict, conditions: tuple, audit, lost: str) -> None:
        """One conditional write. With audit events it is one transaction: the change and
        its audit record are committed together or not at all."""
        if not audit:
            try:
                self._table.put(item, *conditions)
            except ConditionFailed:
                raise WorkspaceError(lost) from None
            return
        try:
            self._table.transact(
                [self._table.put_op(item, *conditions), *audit_operations(self._table, audit)]
            )
        except TransactionRejected as error:
            # Only the first item carries a business condition.
            raise WorkspaceError(
                lost if error.failed and error.failed[0] else "workspace_storage_failed"
            ) from None

    def _insert(self, item: dict, audit=()) -> None:
        self._write(item, (("not_exists", "pk"),), audit, "conflict")

    def _replace(self, item: dict, expected_revision: int, *extra, audit=()) -> None:
        self._write(
            item,
            (("exists", "pk"), ("eq", "revision", expected_revision), *extra),
            audit,
            "stale_revision",
        )

    @_guard
    def create_workspace(self, workspace, *, audit=()):
        self._insert(self._workspace_item(workspace), audit)
        return workspace

    @_guard
    def get_workspace(self, initiative_id, workspace_id):
        return self._load(Workspace, keys.workspace_pk(initiative_id, workspace_id), keys.META)

    @_guard
    def update_workspace(self, workspace, *, expected_revision, audit=()):
        self._replace(self._workspace_item(workspace), expected_revision, audit=audit)
        return workspace

    def _current_workspaces(self, partition, current, *, limit, cursor, **query):
        """List workspaces through an index, returning only what the base table says now.

        A global secondary index is eventually consistent: after a workspace becomes
        private, is archived or changes owner, the index can still return its old entry
        and old document for a while. Index rows are therefore only candidates. Each one
        is re-read from the base table with a consistent read, and the authoritative
        record is returned only if `current(workspace)` still holds. The index's copy of
        the document is never returned. A failed base read fails the listing.

        Candidates are fetched exactly as many at a time as are still needed, so the
        cursor always points just past the last candidate examined: nothing is skipped
        or repeated across pages. A page can be short (even empty) and still carry a
        cursor when the bounded number of rounds runs out; callers follow the cursor.
        """
        found: list[Workspace] = []
        for _ in range(_LISTING_ROUNDS):
            candidates, cursor = self._table.query(
                partition, limit=limit - len(found), cursor=cursor, newest_first=True, **query
            )
            for candidate in candidates:
                item = self._table.get(candidate["pk"], candidate["sk"])
                if item is None or item.get("entity") != "workspace":
                    continue  # deleted since the index entry was written
                workspace = Workspace.model_validate_json(item["doc"])
                if (
                    keys.workspace_pk(workspace.initiative_id, workspace.workspace_id),
                    keys.META,
                ) != (candidate["pk"], candidate["sk"]):
                    raise ValueError("workspace record does not match its key")
                if current(workspace):
                    found.append(workspace)
            if cursor is None or len(found) >= limit:
                break
        return Page[Workspace](items=tuple(found), next_cursor=cursor)

    @_guard
    def list_owned(self, initiative_id, provider, principal_id, status, *, limit, cursor):
        return self._current_workspaces(
            keys.owner_gsi2pk(initiative_id, provider, principal_id),
            lambda w: (
                (w.initiative_id, w.owner_provider, w.owner_id, w.status)
                == (initiative_id, provider, principal_id, status)
            ),
            prefix=keys.owner_workspace_gsi2sk(status),
            index=GSI2,
            limit=limit,
            cursor=cursor,
        )

    @_guard
    def list_shared(self, initiative_id, status, *, limit, cursor):
        return self._current_workspaces(
            keys.shared_workspaces_gsi1pk(initiative_id, status),
            lambda w: (
                (w.initiative_id, w.visibility, w.status) == (initiative_id, "initiative", status)
            ),
            index=GSI1,
            limit=limit,
            cursor=cursor,
        )

    def _session_item(self, session: Session) -> dict:
        return self._item(
            keys.workspace_pk(session.initiative_id, session.workspace_id),
            keys.session_sk(session.session_id),
            "session",
            session,
            revision=session.revision,
        )

    @_guard
    def create_session(self, session):
        self._insert(self._session_item(session))
        return session

    @_guard
    def get_session(self, initiative_id, workspace_id, session_id):
        return self._load(
            Session, keys.workspace_pk(initiative_id, workspace_id), keys.session_sk(session_id)
        )

    @_guard
    def update_session(self, session, *, expected_revision):
        self._replace(self._session_item(session), expected_revision)
        return session

    @_guard
    def list_sessions(self, initiative_id, workspace_id, *, limit, cursor):
        return self._page(
            Session,
            keys.workspace_pk(initiative_id, workspace_id),
            prefix=keys.session_sk(),
            limit=limit,
            cursor=cursor,
        )

    @_guard
    def append_event(self, event, session, *, expected_revision):
        pk = keys.workspace_pk(event.initiative_id, event.workspace_id)
        try:
            self._table.transact(
                [
                    self._table.put_op(
                        self._item(
                            pk,
                            keys.session_event_sk(event.session_id, event.sequence),
                            "session_event",
                            event,
                        ),
                        ("not_exists", "pk"),
                    ),
                    self._table.put_op(
                        self._session_item(session),
                        ("exists", "pk"),
                        ("eq", "revision", expected_revision),
                    ),
                ]
            )
        except TransactionRejected:
            raise WorkspaceError("stale_revision") from None
        return event

    @_guard
    def list_events(self, initiative_id, workspace_id, session_id, *, limit, cursor):
        items, token = self._table.query(
            keys.workspace_pk(initiative_id, workspace_id),
            prefix=keys.session_event_sk(session_id),
            limit=limit,
            cursor=cursor,
        )
        return Page[SessionEvent](
            items=tuple(SessionEvent.model_validate_json(item["doc"]) for item in items),
            next_cursor=token,
        )

    def _task_item(self, task: TaskRecord) -> dict:
        return self._item(
            keys.workspace_pk(task.initiative_id, task.workspace_id),
            keys.task_sk(task.task_id),
            "task",
            task,
            revision=task.revision,
            execution_revision=task.execution_revision,
        )

    @_guard
    def create_task(self, task, *, audit=()):
        self._insert(self._task_item(task), audit)
        return task

    @_guard
    def get_task(self, initiative_id, workspace_id, task_id):
        return self._load(
            TaskRecord, keys.workspace_pk(initiative_id, workspace_id), keys.task_sk(task_id)
        )

    @_guard
    def update_task(self, task, *, expected_revision, reference=None, audit=()):
        # The projected execution revision is monotonic even for a writer holding a fresh
        # task revision, so a slow worker cannot publish an older execution state.
        monotonic = ("le", "execution_revision", task.execution_revision)
        if reference is None:
            self._replace(self._task_item(task), expected_revision, monotonic, audit=audit)
            return task
        if (reference.initiative_id, reference.workspace_id, reference.task_id) != (
            task.initiative_id,
            task.workspace_id,
            task.task_id,
        ):
            raise WorkspaceError("conflict")
        try:
            self._table.transact(
                [
                    self._table.put_op(
                        self._task_item(task),
                        ("exists", "pk"),
                        ("eq", "revision", expected_revision),
                        monotonic,
                    ),
                    self._table.put_op(
                        self._item(
                            keys.execution_pk(reference.initiative_id, reference.execution_id),
                            keys.TASK_REFERENCE,
                            "task_reference",
                            reference,
                        ),
                        ("not_exists", "pk"),
                    ),
                    *audit_operations(self._table, audit),
                ]
            )
        except TransactionRejected as error:
            raise WorkspaceError(
                "conflict" if len(error.failed) > 1 and error.failed[1] else "stale_revision"
            ) from None
        return task

    @_guard
    def list_tasks(self, initiative_id, workspace_id, *, limit, cursor):
        return self._page(
            TaskRecord,
            keys.workspace_pk(initiative_id, workspace_id),
            prefix=keys.task_sk(),
            limit=limit,
            cursor=cursor,
        )

    @_guard
    def find_task_reference(self, initiative_id, execution_id):
        return self._load(
            TaskReference, keys.execution_pk(initiative_id, execution_id), keys.TASK_REFERENCE
        )

    @_guard
    def link_approval(self, link, *, audit=()):
        item = self._item(
            keys.workspace_pk(link.initiative_id, link.workspace_id),
            keys.approval_link_sk(link.task_id, link.approval_id),
            "approval_link",
            link,
        )
        # The reverse reference lets an approver find the task an approval belongs to.
        reverse = self._item(
            keys.approval_ref_pk(link.initiative_id, link.approval_id),
            keys.META,
            "approval_ref",
            link,
        )
        try:
            self._table.transact(
                [
                    self._table.put_op(item, ("not_exists", "pk")),
                    self._table.put_op(reverse),
                    *audit_operations(self._table, audit),
                ]
            )
        except TransactionRejected as error:
            raise WorkspaceError(
                "conflict" if error.failed and error.failed[0] else "workspace_storage_failed"
            ) from None
        return link

    @_guard
    def find_approval_link(self, initiative_id, approval_id):
        return self._load(ApprovalLink, keys.approval_ref_pk(initiative_id, approval_id), keys.META)

    @_guard
    def list_approvals(self, initiative_id, workspace_id, task_id, *, limit, cursor):
        items, token = self._table.query(
            keys.workspace_pk(initiative_id, workspace_id),
            prefix=keys.approval_link_sk(task_id),
            limit=limit,
            cursor=cursor,
        )
        return Page[ApprovalLink](
            items=tuple(ApprovalLink.model_validate_json(item["doc"]) for item in items),
            next_cursor=token,
        )
