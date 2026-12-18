"""Live check for a PostgreSQL/pgvector knowledge connection.

``connect(secret, timeout=...)`` is the same TLS-only connector retrieval uses, so a connection
that validates here is reachable the way an agent will reach it. Both statements run in a
read-only transaction with a statement timeout. Driver errors can name hosts and roles, so
none of their text leaves this module.
"""

from ai_dlc.application.connections.ports import DiscoveredTarget, ProbeFailure
from ai_dlc.application.secrets import CredentialRejected

_TABLES = """
SELECT table_schema, table_name
FROM information_schema.columns
WHERE udt_name = 'vector' AND table_schema NOT IN ('pg_catalog', 'information_schema')
GROUP BY table_schema, table_name
ORDER BY table_schema, table_name
LIMIT %s
"""


class PgVectorProbe:
    def __init__(self, connect) -> None:
        self._connect = connect

    def _query(self, secret, sql: str, parameters: tuple, timeout: float) -> list[tuple]:
        try:
            connection = self._connect(secret, timeout=timeout)
        except CredentialRejected:
            raise
        except TimeoutError:
            raise ProbeFailure("endpoint_timeout") from None
        except Exception:
            raise ProbeFailure("endpoint_unreachable") from None
        try:
            cursor = connection.cursor()
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(f"SET LOCAL statement_timeout = {max(1, int(timeout * 1000))}")
            cursor.execute(sql, parameters)
            rows = [tuple(row) for row in cursor.fetchall()]
            connection.rollback()
            return rows
        except Exception:
            raise ProbeFailure("permission_denied") from None
        finally:
            try:
                connection.close()
            except Exception:  # noqa: BLE001, S110 - nothing useful to do with a failed close
                pass

    def validate(self, endpoint, secret, *, timeout: float) -> None:
        if self._query(secret, "SELECT 1", (), timeout) != [(1,)]:
            raise ProbeFailure("unexpected_response")

    def discover(self, endpoint, secret, *, query, limit: int, timeout: float):
        """Tables that have a vector column, which is what a knowledge binding points at."""
        rows = self._query(secret, _TABLES, (200,), timeout)
        found = []
        for schema, table in rows:
            name = f"{schema}.{table}"
            if query and query.lower() not in name.lower():
                continue
            found.append(DiscoveredTarget(name, name, {"table": table, "namespace": schema}, False))
        return tuple(found[:limit])
