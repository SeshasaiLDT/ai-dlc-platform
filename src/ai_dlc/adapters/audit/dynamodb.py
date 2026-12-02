"""DynamoDB audit store: create-only items, partitioned by initiative and day.

This class has no update or delete method, and every write is conditional on the item not
existing. That makes the trail append-only *through the application*. It does not make the
table tamper-proof: anyone with `dynamodb:PutItem`/`UpdateItem`/`DeleteItem` on the table
can still change it. See docs/architecture/audit-trail.md for the storage controls.
"""

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.schema import GSI2
from ai_dlc.adapters.dynamodb.table import ConditionFailed, InvalidCursor, OperationalTable
from ai_dlc.application.audit.models import AuditEvent
from ai_dlc.application.workspace.models import Page
from ai_dlc.application.workspace.ports import WorkspaceError


def audit_item(event: AuditEvent) -> dict:
    sk = keys.audit_sk(event.occurred_at, event.event_id)
    return {
        "pk": keys.audit_pk(event.initiative_id, event.occurred_at),
        "sk": sk,
        "entity": "audit_event",
        "initiative_id": event.initiative_id,
        "doc": event.model_dump_json(),
        "gsi2pk": keys.audit_target_gsi2pk(event.initiative_id, event.target_type, event.target_id),
        "gsi2sk": sk,
    }


def audit_operations(table: OperationalTable, events) -> list[dict]:
    """Transaction items that commit these events together with a state change, or not at all."""
    return [table.put_op(audit_item(event), ("not_exists", "pk")) for event in events]


class DynamoDbAuditStore:
    def __init__(self, client, table_name: str):
        self._table = OperationalTable(client, table_name)

    def append(self, event: AuditEvent) -> None:
        try:
            self._table.put(audit_item(event), ("not_exists", "pk"))
        except ConditionFailed:
            raise ValueError("audit event already exists") from None

    def _page(self, partition, *, index=None, limit, cursor):
        try:
            items, token = self._table.query(
                partition, index=index, limit=limit, cursor=cursor, newest_first=True
            )
        except InvalidCursor:
            raise WorkspaceError("invalid_cursor") from None
        return Page[AuditEvent](
            items=tuple(AuditEvent.model_validate_json(item["doc"]) for item in items),
            next_cursor=token,
        )

    def list_day(self, initiative_id, day, *, limit, cursor):
        from datetime import UTC, datetime

        instant = datetime(day.year, day.month, day.day, tzinfo=UTC)
        return self._page(keys.audit_pk(initiative_id, instant), limit=limit, cursor=cursor)

    def list_target(self, initiative_id, target_type, target_id, *, limit, cursor):
        return self._page(
            keys.audit_target_gsi2pk(initiative_id, target_type, target_id),
            index=GSI2,
            limit=limit,
            cursor=cursor,
        )
