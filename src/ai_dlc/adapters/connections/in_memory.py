"""A process-local connection store for tests and local runs. Never composed into a deployment."""

from threading import Lock

from ai_dlc.application.connections.models import Connection, ConnectionConflict, ConnectionExists


class InMemoryConnectionRepository:
    def __init__(self) -> None:
        self._records: dict[str, Connection] = {}
        self._lock = Lock()

    def insert(self, connection: Connection) -> None:
        with self._lock:
            if connection.connection_id in self._records:
                raise ConnectionExists
            self._records[connection.connection_id] = connection

    def find(self, connection_id: str) -> Connection | None:
        with self._lock:
            return self._records.get(connection_id)

    def list_all(self) -> tuple[Connection, ...]:
        with self._lock:
            return tuple(self._records[key] for key in sorted(self._records))

    def replace(self, connection: Connection, *, expected_revision: int) -> None:
        with self._lock:
            current = self._records.get(connection.connection_id)
            if (
                current is None
                or current.revision != expected_revision
                or connection.revision != expected_revision + 1
            ):
                raise ConnectionConflict
            self._records[connection.connection_id] = connection
