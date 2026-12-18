"""DynamoDB connection store: one item per connection, shared by every runtime.

Each write is a single conditional put: create only if absent, replace only if the stored
revision is the one the caller read. Reads are consistent base-table reads, so a connection
disabled in one runtime is refused by the next call in any other.
"""

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.table import ConditionFailed, OperationalTable, StoreUnavailable
from ai_dlc.application.connections.models import Connection, ConnectionConflict, ConnectionExists


def _item(connection: Connection) -> dict:
    return {
        "pk": keys.CONNECTIONS_PK,
        "sk": keys.connection_sk(connection.connection_id),
        "entity": "connection",
        "revision": connection.revision,
        "doc": connection.model_dump_json(),
    }


def _connection(item: dict) -> Connection:
    try:
        connection = Connection.model_validate_json(item["doc"])
        if (
            item["sk"] != keys.connection_sk(connection.connection_id)
            or item["revision"] != connection.revision
        ):
            raise ValueError
        return connection
    except Exception:
        # A record that does not match its key is damage, not data.
        raise StoreUnavailable from None


class DynamoDbConnectionRepository:
    def __init__(self, client, table_name: str) -> None:
        self._table = OperationalTable(client, table_name)

    def insert(self, connection: Connection) -> None:
        try:
            self._table.put(_item(connection), ("not_exists", "pk"))
        except ConditionFailed:
            raise ConnectionExists from None

    def find(self, connection_id: str) -> Connection | None:
        try:
            sk = keys.connection_sk(connection_id)
        except ValueError:
            return None
        item = self._table.get(keys.CONNECTIONS_PK, sk) if connection_id else None
        return None if item is None else _connection(item)

    def list_all(self) -> tuple[Connection, ...]:
        items = self._table.query_all(keys.CONNECTIONS_PK, prefix=keys.connection_sk())
        return tuple(_connection(item) for item in items)

    def replace(self, connection: Connection, *, expected_revision: int) -> None:
        if type(expected_revision) is not int or connection.revision != expected_revision + 1:
            raise ConnectionConflict
        try:
            self._table.put(_item(connection), ("eq", "revision", expected_revision))
        except ConditionFailed:
            raise ConnectionConflict from None
