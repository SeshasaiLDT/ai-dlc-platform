"""DynamoDB artifact metadata (AIDLC-63). Bodies are never stored here."""

from ai_dlc.adapters.audit.dynamodb import audit_operations
from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.schema import GSI1
from ai_dlc.adapters.dynamodb.table import (
    ConditionFailed,
    InvalidCursor,
    OperationalTable,
    StoreUnavailable,
    TransactionRejected,
)
from ai_dlc.application.artifacts.models import ArtifactApproval, ArtifactEdge, ArtifactRecord
from ai_dlc.application.artifacts.ports import ArtifactError
from ai_dlc.application.workspace.models import ArtifactLink, Page


def _guard(operation):
    def wrapped(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except ArtifactError:
            raise
        except InvalidCursor:
            raise ArtifactError("invalid_cursor") from None
        except (StoreUnavailable, ValueError):
            raise ArtifactError("artifact_storage_failed") from None

    return wrapped


class DynamoDbArtifactRepository:
    def __init__(self, client, table_name: str):
        self._table = OperationalTable(client, table_name)

    @staticmethod
    def _meta(record: ArtifactRecord) -> dict:
        pending = record.status == "pending"
        return {
            "pk": keys.artifact_pk(record.initiative_id, record.artifact_id),
            "sk": keys.META,
            "entity": "artifact",
            "initiative_id": record.initiative_id,
            "doc": record.model_dump_json(),
            "status": record.status,
            "kind": record.kind,
            "sha256": record.sha256,
            "revision": record.revision,
            # Sparse: only unfinished publications appear in the reconciliation index.
            "gsi1pk": keys.artifact_pending_gsi1pk(record.initiative_id) if pending else None,
            "gsi1sk": f"{keys.timestamp(record.created_at)}#{record.artifact_id}"
            if pending
            else None,
        }

    @staticmethod
    def _plain(pk, sk, entity, model) -> dict:
        return {
            "pk": pk,
            "sk": sk,
            "entity": entity,
            "initiative_id": model.initiative_id
            if hasattr(model, "initiative_id")
            else keys.partition_initiative(pk),
            "doc": model.model_dump_json(),
        }

    @_guard
    def reserve(self, record):
        if record.status != "pending":
            raise ArtifactError("conflict")
        try:
            self._table.put(self._meta(record), ("not_exists", "pk"))
        except ConditionFailed:
            raise ArtifactError("conflict") from None
        return record

    @_guard
    def get(self, initiative_id, artifact_id):
        item = self._table.get(keys.artifact_pk(initiative_id, artifact_id), keys.META)
        return ArtifactRecord.model_validate_json(item["doc"]) if item else None

    @_guard
    def publish(self, record, *, extra=(), audit=()):
        if record.status != "published":
            raise ArtifactError("conflict")
        table, initiative = self._table, record.initiative_id
        workspace = keys.workspace_pk(initiative, record.workspace_id)
        link = ArtifactLink(
            artifact_id=record.artifact_id,
            workspace_id=record.workspace_id,
            initiative_id=initiative,
            task_id=record.task_id,
            kind=record.kind,
            created_at=record.published_at,
            sensitivity=record.sensitivity,
            created_by=record.created_by,
            created_provider=record.created_provider,
        )
        operations = [
            table.put_op(
                self._meta(record),
                ("exists", "pk"),
                ("eq", "status", "pending"),
                ("eq", "revision", record.revision - 1),
                ("eq", "sha256", record.sha256),
            ),
            # The workspace must exist: an artifact cannot be attached to nothing.
            table.check_op(workspace, keys.META, ("exists", "pk")),
            table.put_op(
                self._plain(
                    workspace, keys.artifact_link_sk(record.artifact_id), "artifact_link", link
                ),
                ("not_exists", "pk"),
            ),
        ]
        if record.task_id is not None:
            operations.append(
                table.put_op(
                    self._plain(
                        workspace,
                        keys.task_artifact_sk(record.task_id, record.artifact_id),
                        "task_artifact_link",
                        link,
                    ),
                    ("not_exists", "pk"),
                )
            )
        for item in record.predecessors:
            edge = ArtifactEdge(
                artifact_id=record.artifact_id,
                predecessor_id=item.artifact_id,
                relation=item.relation,
            )
            ancestor = keys.artifact_pk(initiative, item.artifact_id)
            operations += [
                # Same initiative by construction of the key; must still be published.
                table.check_op(
                    ancestor, keys.META, ("exists", "pk"), ("eq", "status", "published")
                ),
                table.put_op(
                    self._plain(
                        keys.artifact_pk(initiative, record.artifact_id),
                        keys.predecessor_sk(item.artifact_id),
                        "artifact_predecessor",
                        edge,
                    ),
                    ("not_exists", "pk"),
                ),
                table.put_op(
                    self._plain(
                        ancestor,
                        keys.successor_sk(record.artifact_id),
                        "artifact_successor",
                        edge,
                    ),
                    ("not_exists", "pk"),
                ),
            ]
            if item.relation == "implements":
                operations.append(
                    table.check_op(ancestor, keys.ARTIFACT_APPROVAL, ("exists", "pk"))
                )
        operations.extend(extra)
        operations.extend(audit_operations(table, audit))
        try:
            table.transact(operations)
        except TransactionRejected:
            raise ArtifactError("publish_conflict") from None
        return record

    @_guard
    def abandon(self, record, *, extra=(), audit=()):
        if record.status != "abandoned":
            raise ArtifactError("conflict")
        try:
            self._table.transact(
                [
                    self._table.put_op(
                        self._meta(record), ("exists", "pk"), ("eq", "status", "pending")
                    ),
                    *extra,
                    *audit_operations(self._table, audit),
                ]
            )
        except TransactionRejected:
            raise ArtifactError("conflict") from None
        return record

    @_guard
    def approve(self, approval, *, extra=(), audit=()):
        pk = keys.artifact_pk(approval.initiative_id, approval.artifact_id)
        try:
            self._table.transact(
                [
                    self._table.check_op(
                        pk,
                        keys.META,
                        ("exists", "pk"),
                        ("eq", "status", "published"),
                        ("eq", "sha256", approval.sha256),
                    ),
                    self._table.put_op(
                        self._plain(pk, keys.ARTIFACT_APPROVAL, "artifact_approval", approval),
                        ("not_exists", "pk"),
                    ),
                    *extra,
                    *audit_operations(self._table, audit),
                ]
            )
        except TransactionRejected as error:
            raise ArtifactError(
                "already_approved" if len(error.failed) > 1 and error.failed[1] else "conflict"
            ) from None
        return approval

    @_guard
    def get_approval(self, initiative_id, artifact_id):
        item = self._table.get(keys.artifact_pk(initiative_id, artifact_id), keys.ARTIFACT_APPROVAL)
        return ArtifactApproval.model_validate_json(item["doc"]) if item else None

    def _links(self, partition, prefix, limit, cursor):
        items, token = self._table.query(
            partition, prefix=prefix, limit=limit, cursor=cursor, newest_first=True
        )
        return Page[ArtifactLink](
            items=tuple(ArtifactLink.model_validate_json(item["doc"]) for item in items),
            next_cursor=token,
        )

    @_guard
    def list_workspace(self, initiative_id, workspace_id, *, limit, cursor):
        return self._links(
            keys.workspace_pk(initiative_id, workspace_id), keys.artifact_link_sk(), limit, cursor
        )

    @_guard
    def list_task(self, initiative_id, workspace_id, task_id, *, limit, cursor):
        return self._links(
            keys.workspace_pk(initiative_id, workspace_id),
            keys.task_artifact_sk(task_id),
            limit,
            cursor,
        )

    @_guard
    def successors(self, initiative_id, artifact_id, *, limit, cursor):
        items, token = self._table.query(
            keys.artifact_pk(initiative_id, artifact_id),
            prefix=keys.successor_sk(),
            limit=limit,
            cursor=cursor,
        )
        return Page[ArtifactEdge](
            items=tuple(ArtifactEdge.model_validate_json(item["doc"]) for item in items),
            next_cursor=token,
        )

    @_guard
    def list_pending(self, initiative_id, *, limit, cursor):
        """Oldest first. Eventually consistent: the conditional write decides, not this list."""
        items, token = self._table.query(
            keys.artifact_pending_gsi1pk(initiative_id), index=GSI1, limit=limit, cursor=cursor
        )
        return Page[ArtifactRecord](
            items=tuple(ArtifactRecord.model_validate_json(item["doc"]) for item in items),
            next_cursor=token,
        )
