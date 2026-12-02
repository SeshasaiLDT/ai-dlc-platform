"""DynamoDB trace store: spans of one trace in one initiative-scoped partition, with TTL.

This serves the workspace trace view. It is not a replacement for a tracing backend;
export to one by adding another SpanSink.
"""

from datetime import timedelta

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.table import InvalidCursor, OperationalTable
from ai_dlc.application.observability.tracing import Span
from ai_dlc.application.workspace.models import Page
from ai_dlc.application.workspace.ports import WorkspaceError


class DynamoDbTraceStore:
    def __init__(self, client, table_name: str, *, retention: timedelta = timedelta(days=30)):
        self._table, self._retention = OperationalTable(client, table_name), retention

    def record(self, span: Span) -> None:
        if span.initiative_id is None:
            return  # nothing unscoped is ever stored in the operational table
        self._table.put(
            {
                # Same span, same key: redelivery overwrites with identical content.
                "pk": keys.trace_pk(span.initiative_id, span.trace_id),
                "sk": keys.span_sk(span.start, span.span_id),
                "entity": "span",
                "initiative_id": span.initiative_id,
                "doc": span.model_dump_json(),
                "expires_at": int((span.end + self._retention).timestamp()),
            }
        )

    def list(self, initiative_id, trace_id, *, limit, cursor):
        try:
            items, token = self._table.query(
                keys.trace_pk(initiative_id, trace_id),
                prefix=keys.span_sk(),
                limit=limit,
                cursor=cursor,
            )
        except InvalidCursor:
            raise WorkspaceError("invalid_cursor") from None
        return Page[Span](
            items=tuple(Span.model_validate_json(item["doc"]) for item in items),
            next_cursor=token,
        )
