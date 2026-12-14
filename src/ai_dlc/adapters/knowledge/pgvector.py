"""PostgreSQL + pgvector behind the ``VectorSearch`` port (AIDLC-88, AIDLC-85).

The Knowledge Service decides *what* may be read: it resolves the Resource Binding and hands this
adapter a ``PhysicalQuery`` whose required filters always include the initiative and the logical
source. This adapter decides only *how*: it turns that query into one parameterized statement in
which every filter sits in ``WHERE``, ahead of the vector ordering and its ``LIMIT``, so a shared
table or a shared HNSW index never yields another initiative's rows to trim afterwards.

Credentials come from ``ConnectionSecrets`` by the binding's connection alias. They are read at
the moment of connecting, never stored on this object, never logged, and never returned. A
connection the database rejects triggers one re-read of the secret (rotation), not a retry loop.

Expected table (one per binding ``namespace.table``; see ``infrastructure/terraform`` schema):
``content text``, ``embedding vector(n)``, and one column per ``ChunkMetadata`` field.

The driver and the embedding model are injected. ``pg8000_connect`` and ``BedrockEmbedder`` are
the staging defaults. Verified here against a statement-level double only: no test in this
repository runs it against a live PostgreSQL server.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from re import fullmatch
from typing import Protocol

from ai_dlc.application.knowledge.models import ChunkMetadata, Hit
from ai_dlc.application.knowledge.service import PhysicalQuery
from ai_dlc.application.resource_bindings.models import ResourceType
from ai_dlc.application.secrets import ConnectionSecret, ConnectionSecrets, CredentialRejected

_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]{0,62}"
_COLUMNS = tuple(ChunkMetadata.model_fields)
#: Caller filters that are not plain column equality.
_PREFIX_FILTERS = {"path_prefix": "path"}


class Embedder(Protocol):
    profile: str

    def embed(self, text: str) -> list[float]: ...


def _quoted(name: str) -> str:
    # Names come from validated bindings and a fixed column list; this is the second check.
    if fullmatch(_IDENTIFIER, name) is None:
        raise ValueError("invalid SQL identifier")
    return f'"{name}"'


def _like_prefix(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def build_statement(
    query: PhysicalQuery, vector: list[float], profile: str
) -> tuple[str, tuple[object, ...]]:
    """One statement; every value is a bound parameter and every filter precedes the ordering."""
    relation = _quoted(query.table)
    if query.namespace is not None:
        relation = f"{_quoted(query.namespace)}.{relation}"
    literal = "[" + ",".join(repr(float(item)) for item in vector) + "]"
    where, values = [], []
    for name, value in query.required_filters:
        where.append(f"{_quoted(name)} = %s")
        values.append(value)
    for name, value in query.caller_filters:
        if name in _PREFIX_FILTERS:
            where.append(f"{_quoted(_PREFIX_FILTERS[name])} LIKE %s ESCAPE '\\'")
            values.append(_like_prefix(value))
        else:
            where.append(f"{_quoted(name)} = %s")
            values.append(value)
    # Vectors from different embedding spaces are never compared.
    where.append('"embedding_profile" = %s')
    values.append(profile)
    if not any(name == "initiative_id" for name, _ in query.required_filters):
        raise ValueError("an initiative filter is required in every topology")
    columns = ", ".join(_quoted(name) for name in _COLUMNS)
    sql = (
        f'SELECT "content", 1 - ("embedding" <=> %s::vector) AS score, {columns} '
        f"FROM {relation} WHERE {' AND '.join(where)} "
        'ORDER BY "embedding" <=> %s::vector LIMIT %s'
    )
    return sql, (literal, *values, literal, int(query.top_k))


class PgVectorSearch:
    def __init__(
        self,
        secrets: ConnectionSecrets,
        embedder: Embedder,
        connect: Callable[[ConnectionSecret], object],
        *,
        iterative_scan: bool = True,
        statement_timeout_ms: int = 10_000,
    ) -> None:
        self._secrets, self._embedder, self._connect = secrets, embedder, connect
        self._iterative, self._timeout = iterative_scan, int(statement_timeout_ms)

    def search(self, query: PhysicalQuery) -> list[Hit]:
        initiative = dict(query.required_filters).get("initiative_id")
        if not isinstance(initiative, str):
            raise ValueError("an initiative filter is required in every topology")
        vector = self._embedder.embed(query.query)
        sql, parameters = build_statement(query, vector, self._embedder.profile)
        rows = self._secrets.with_rotation(
            ResourceType.KNOWLEDGE,
            query.connection_alias,
            initiative_id=initiative,
            use=lambda secret: self._run(secret, sql, parameters),
        )
        return [
            Hit(
                text=row[0], score=float(row[1]), metadata=dict(zip(_COLUMNS, row[2:], strict=True))
            )
            for row in rows
        ]

    def _run(self, secret: ConnectionSecret, sql: str, parameters: tuple) -> list[tuple]:
        connection = self._connect(secret)
        try:
            cursor = connection.cursor()
            # Read-only, bounded, and (pgvector >= 0.8) keeps scanning the index until enough
            # rows pass the filters instead of returning a short page.
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(f"SET LOCAL statement_timeout = {self._timeout}")
            if self._iterative:
                cursor.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            cursor.execute(sql, parameters)
            rows = [tuple(row) for row in cursor.fetchall()]
            connection.rollback()
            return rows
        finally:
            connection.close()


def pg8000_connect(secret: ConnectionSecret):
    """TLS-only connection with the optional ``pg8000`` driver (the ``aws`` extra)."""
    import ssl

    import pg8000.dbapi

    try:
        connection = pg8000.dbapi.connect(
            user=secret.reveal("username"),
            password=secret.reveal("password"),
            host=secret.reveal("host"),
            port=int(secret.reveal("port")) if secret.has("port") else 5432,
            database=secret.reveal("dbname"),
            ssl_context=ssl.create_default_context(),
            timeout=10,
        )
    except pg8000.dbapi.DatabaseError as error:
        detail = error.args[0] if error.args and isinstance(error.args[0], dict) else {}
        # 28P01 invalid_password, 28000 invalid_authorization_specification
        if detail.get("C") in {"28P01", "28000"}:
            raise CredentialRejected from None
        raise RuntimeError("knowledge store connection failed") from None
    except Exception:  # noqa: BLE001 - driver and socket errors can name the host and port
        raise RuntimeError("knowledge store connection failed") from None
    connection.autocommit = False
    return connection


class BedrockEmbedder:
    """Amazon Titan Text Embeddings V2 through an injected ``bedrock-runtime`` client."""

    def __init__(self, client, *, model_id: str, dimensions: int, profile: str) -> None:
        self._client, self._model, self._dimensions = client, model_id, dimensions
        self.profile, self.model_id = profile, model_id

    def embed(self, text: str) -> list[float]:
        response = self._client.invoke_model(
            modelId=self._model,
            contentType="application/json",
            accept="application/json",
            body=json.dumps({"inputText": text, "dimensions": self._dimensions, "normalize": True}),
        )
        vector = json.loads(response["body"].read())["embedding"]
        if len(vector) != self._dimensions:
            raise ValueError("unexpected embedding size")
        return [float(item) for item in vector]


def query_embedder(client, *, model_id: str, dimensions: int, profile: str) -> Embedder:
    """The query embedder for a configured model: Cohere Embed for ``cohere.embed-*``, else Titan.

    Each model family has its own request body. Any model that is not Cohere Embed keeps the
    Titan request this platform has always sent, so existing configurations do not change.
    """
    from .cohere_query import CohereQueryEmbedder, is_cohere_embedding_model

    if is_cohere_embedding_model(model_id):
        return CohereQueryEmbedder(
            client, model_id=model_id, dimensions=dimensions, profile=profile
        )
    return BedrockEmbedder(client, model_id=model_id, dimensions=dimensions, profile=profile)
