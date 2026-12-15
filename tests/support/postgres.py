"""A real PostgreSQL server with pgvector, for tests that must run the checked-in SQL.

Opt-in: set ``AIDLC_TEST_POSTGRES_URL`` (``postgresql://host:port/database``, no credentials)
and ``PGPASSWORD`` for the ``postgres`` superuser of a disposable server, for example::

    docker run -d -e POSTGRES_PASSWORD=local-test-only -p 127.0.0.1:55432:5432 \\
        pgvector/pgvector:pg16

Without the variable every test that uses ``requires_postgres`` is skipped and says so. The
tests create and drop the ``knowledge`` schema: never point this at a database that matters.
"""

from __future__ import annotations

import os
import secrets as random
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from ai_dlc.application.secrets import ConnectionSecret

ROOT = Path(__file__).resolve().parents[2]
URL = os.environ.get("AIDLC_TEST_POSTGRES_URL", "")
requires_postgres = pytest.mark.skipif(
    not URL, reason="AIDLC_TEST_POSTGRES_URL is not set: no PostgreSQL with pgvector to test on"
)
READER = "aidlc_reader"
# The role is shared by every database on the server, so its password is one per test run.
READER_PASSWORD = random.token_hex(16)


def statements(name: str) -> list[str]:
    """The statements of a checked-in SQL file, split the way the deploy script splits them."""
    found = []
    for statement in (ROOT / "infrastructure/database" / name).read_text().split("\n--;\n"):
        lines = [line for line in statement.splitlines() if not line.startswith("--")]
        if "".join(lines).strip():
            found.append("\n".join(lines).strip())
    return found


def plain_connect(secret: ConnectionSecret):
    """The adapter's connection, without TLS: the disposable local server has none."""
    import pg8000.dbapi

    connection = pg8000.dbapi.connect(
        user=secret.reveal("username"),
        password=secret.reveal("password"),
        host=secret.reveal("host"),
        port=int(secret.reveal("port")),
        database=secret.reveal("dbname"),
        timeout=10,
    )
    connection.autocommit = False
    return connection


class Database:
    """The disposable server: superuser statements, and the reader role's connection fields."""

    def __init__(self) -> None:
        parts = urlsplit(URL)
        self.host, self.port = parts.hostname, parts.port or 5432
        self.name = parts.path.lstrip("/") or "postgres"
        self.password = os.environ.get("PGPASSWORD", "")
        self.reader_password = READER_PASSWORD

    def connect(self, user: str = "postgres", password: str | None = None):
        import pg8000.dbapi

        connection = pg8000.dbapi.connect(
            user=user,
            password=self.password if password is None else password,
            host=self.host,
            port=self.port,
            database=self.name,
            timeout=10,
        )
        connection.autocommit = True
        return connection

    def run(self, sql: str, parameters: tuple = (), *, user: str = "postgres") -> list[list]:
        password = self.reader_password if user == READER else None
        connection = self.connect(user, password)
        try:
            cursor = connection.cursor()
            cursor.execute(sql, parameters)
            return [list(row) for row in cursor.fetchall()] if cursor.description else []
        finally:
            connection.close()

    def apply(self, name: str) -> None:
        connection = self.connect()
        try:
            cursor = connection.cursor()
            for statement in statements(name):
                cursor.execute(statement)
        finally:
            connection.close()

    def reset(self, *files: str) -> None:
        """A fresh ``knowledge`` schema with the named SQL files applied in order."""
        self.run("DROP SCHEMA IF EXISTS knowledge CASCADE")
        for name in files:
            self.apply(name)
        self.run(f"ALTER ROLE {READER} PASSWORD '{self.reader_password}'")

    def reader_fields(self) -> dict[str, str]:
        return {
            "username": READER,
            "password": self.reader_password,
            "host": self.host,
            "port": str(self.port),
            "dbname": self.name,
        }
