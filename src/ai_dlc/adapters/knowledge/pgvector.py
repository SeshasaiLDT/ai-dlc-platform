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

Hybrid retrieval adds a second, lexical statement over the same relation
(``build_lexical_statement``): Okapi BM25 computed in SQL from the columns, index and
per-scope statistics that ``infrastructure/database/knowledge-lexical.sql`` maintains. It
carries exactly the same filters as the vector statement, and its statistics are read for the
same initiative and source, so neither candidates nor ranking cross an initiative.

The driver and the embedding model are injected. ``pg8000_connect`` and ``query_embedder`` are
the deployed defaults. ``tests/test_pgvector_adapter.py`` checks the statements against a
double; ``tests/test_hybrid_retrieval_postgres.py`` runs both against PostgreSQL with pgvector.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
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


def _qualified(query: PhysicalQuery, name: str) -> str:
    quoted = _quoted(name)
    return quoted if query.namespace is None else f"{_quoted(query.namespace)}.{quoted}"


def _filters(query: PhysicalQuery, profile: str, alias: str = "") -> tuple[list[str], list]:
    """The conjunction both statements share: required, caller and profile filters, all bound."""
    where, values = [], []
    for name, value in query.required_filters:
        where.append(f"{alias}{_quoted(name)} = %s")
        values.append(value)
    for name, value in query.caller_filters:
        if name in _PREFIX_FILTERS:
            where.append(f"{alias}{_quoted(_PREFIX_FILTERS[name])} LIKE %s ESCAPE '\\'")
            values.append(_like_prefix(value))
        else:
            where.append(f"{alias}{_quoted(name)} = %s")
            values.append(value)
    # Vectors from different embedding spaces are never compared, and a chunk stored under two
    # profiles is one candidate, not two.
    where.append(f'{alias}"embedding_profile" = %s')
    values.append(profile)
    if not any(name == "initiative_id" for name, _ in query.required_filters):
        raise ValueError("an initiative filter is required in every topology")
    return where, values


def build_statement(
    query: PhysicalQuery, vector: list[float], profile: str
) -> tuple[str, tuple[object, ...]]:
    """One statement; every value is a bound parameter and every filter precedes the ordering."""
    relation = _qualified(query, query.table)
    literal = "[" + ",".join(repr(float(item)) for item in vector) + "]"
    where, values = _filters(query, profile)
    columns = ", ".join(_quoted(name) for name in _COLUMNS)
    sql = (
        f'SELECT "content", 1 - ("embedding" <=> %s::vector) AS score, {columns} '
        f"FROM {relation} WHERE {' AND '.join(where)} "
        'ORDER BY "embedding" <=> %s::vector LIMIT %s'
    )
    return sql, (literal, *values, literal, int(query.top_k))


#: Okapi BM25 constants (Robertson and Zaragoza), the values Lucene and Elasticsearch default to.
BM25_K1, BM25_B = 1.2, 0.75
#: Row order when two chunks score the same, so a result never depends on physical row order.
_TIE_ORDER = ("document_id", "repository", "path", "revision", "chunk_index", "ingestion_id")


def build_lexical_statement(
    query: PhysicalQuery, profile: str, *, max_terms: int = 32
) -> tuple[str, tuple[object, ...]]:
    """Okapi BM25 over the chunks of one authorized scope, as one parameterized statement.

    ``score = sum over question terms of
    idf(t) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))``
    with ``idf(t) = ln(1 + (N - df + 0.5) / (df + 0.5))``, the non-negative form. ``tf`` and
    ``dl`` come from the chunk; ``N``, ``avgdl`` and ``df`` come from the statistics rows of
    this initiative, source and profile and from nowhere else. A term counts once however often
    the question repeats it.

    Only chunks that contain at least one question term are read, through the GIN index, and
    only inside the same filters the vector statement applies. The question's terms are capped
    at ``max_terms``, rarest first, so a long question cannot widen the scan without limit.
    The question is tokenized in the database by the function that tokenized the chunks.
    """
    relation = _qualified(query, query.table)
    corpus = _qualified(query, f"{query.table}_lexical_corpus")
    statistics = _qualified(query, f"{query.table}_lexical_terms")
    tokenize, keys = _qualified(query, "lexical_terms"), _qualified(query, "lexical_keys")
    required = dict(query.required_filters)
    scope = (required.get("initiative_id"), required.get("knowledge_source_id"), profile)
    if not all(isinstance(item, str) and item for item in scope):
        raise ValueError("an initiative and a source filter are required in every topology")
    where, values = _filters(query, profile, alias="d.")
    columns = ", ".join(f"d.{_quoted(name)}" for name in _COLUMNS)
    order = ", ".join(f"d.{_quoted(name)}" for name in _TIE_ORDER)
    in_scope = '"initiative_id" = %s AND "knowledge_source_id" = %s AND "embedding_profile" = %s'
    sql = (
        "WITH corpus AS MATERIALIZED ("
        ' SELECT "chunk_count"::float8 AS n,'
        ' "total_length"::float8 / "chunk_count" AS average_length'
        f' FROM {corpus} WHERE {in_scope} AND "chunk_count" > 0'
        "), weighted AS MATERIALIZED ("
        ' SELECT s."term", ln(1 + (GREATEST(c.n - s."document_frequency", 0) + 0.5)'
        ' / (s."document_frequency" + 0.5)) AS idf'
        f" FROM corpus AS c JOIN {statistics} AS s"
        f" ON s.{in_scope.replace(' AND ', ' AND s.')}"
        f' WHERE s."term" = ANY ({tokenize}(%s)) AND s."document_frequency" > 0'
        " ORDER BY 2 DESC, 1 LIMIT %s"
        ') SELECT d."content", scored.score, ' + columns + f" FROM {relation} AS d"
        " CROSS JOIN corpus AS c CROSS JOIN LATERAL ("
        " SELECT sum(w.idf * f.tf * (%s::float8 + 1) / (f.tf + %s::float8 * (1 - %s::float8"
        ' + %s::float8 * d."lexical_length" / GREATEST(c.average_length, 1)))) AS score'
        " FROM weighted AS w"
        ' CROSS JOIN LATERAL (SELECT (d."lexical_tf" ->> w."term")::float8 AS tf) AS f'
        " WHERE f.tf IS NOT NULL) AS scored"
        f" WHERE {' AND '.join(where)}"
        f' AND {keys}(d."lexical_tf") && ARRAY(SELECT "term" FROM weighted)'
        " AND scored.score IS NOT NULL"
        f" ORDER BY scored.score DESC, {order} LIMIT %s"
    )
    parameters = (
        *scope, *scope, query.query, int(max_terms),
        BM25_K1, BM25_K1, BM25_B, BM25_B,
        *values, int(query.top_k),
    )  # fmt: skip
    return sql, parameters


class PgVectorSearch:
    def __init__(
        self,
        secrets: ConnectionSecrets,
        embedder: Embedder,
        connect: Callable[[ConnectionSecret], object],
        *,
        iterative_scan: bool = True,
        statement_timeout_ms: int = 10_000,
        lexical_timeout_ms: int = 3_000,
        lexical_max_terms: int = 32,
    ) -> None:
        self._secrets, self._embedder, self._connect = secrets, embedder, connect
        self._iterative, self._timeout = iterative_scan, int(statement_timeout_ms)
        self._lexical_timeout, self._max_terms = int(lexical_timeout_ms), int(lexical_max_terms)

    @property
    def embedding_profile(self) -> str:
        return self._embedder.profile

    @property
    def embedding_model(self) -> str | None:
        return getattr(self._embedder, "model_id", None)

    def search(self, query: PhysicalQuery) -> list[Hit]:
        return self.semantic([query])[0]

    def semantic(self, queries: Sequence[PhysicalQuery]) -> list[list[Hit]]:
        """Cosine search for one question over several authorized scopes: one embedding."""
        if len({query.query for query in queries}) != 1:
            raise ValueError("one question per request")
        for query in queries:
            self._initiative(query)
        vector = self._embedder.embed(queries[0].query)
        return [
            self._hits(query, *build_statement(query, vector, self._embedder.profile))
            for query in queries
        ]

    def lexical(self, queries: Sequence[PhysicalQuery]) -> list[list[Hit]]:
        """BM25 search for one question over several authorized scopes. No model call."""
        return [
            self._hits(
                query,
                *build_lexical_statement(query, self._embedder.profile, max_terms=self._max_terms),
                lexical=True,
            )
            for query in queries
        ]

    @staticmethod
    def _initiative(query: PhysicalQuery) -> str:
        initiative = dict(query.required_filters).get("initiative_id")
        if not isinstance(initiative, str):
            raise ValueError("an initiative filter is required in every topology")
        return initiative

    def _hits(
        self, query: PhysicalQuery, sql: str, parameters: tuple, *, lexical: bool = False
    ) -> list[Hit]:
        def use(secret: ConnectionSecret) -> list[tuple]:
            if lexical:
                return self._run(secret, sql, parameters, lexical=True)
            return self._run(secret, sql, parameters)

        rows = self._secrets.with_rotation(
            ResourceType.KNOWLEDGE,
            query.connection_alias,
            initiative_id=self._initiative(query),
            use=use,
        )
        return [
            Hit(
                text=row[0], score=float(row[1]), metadata=dict(zip(_COLUMNS, row[2:], strict=True))
            )
            for row in rows
        ]

    def _run(
        self, secret: ConnectionSecret, sql: str, parameters: tuple, *, lexical: bool = False
    ) -> list[tuple]:
        connection = self._connect(secret)
        try:
            cursor = connection.cursor()
            # Read-only, bounded, and (pgvector >= 0.8) keeps scanning the index until enough
            # rows pass the filters instead of returning a short page.
            cursor.execute("SET TRANSACTION READ ONLY")
            timeout = self._lexical_timeout if lexical else self._timeout
            cursor.execute(f"SET LOCAL statement_timeout = {timeout}")
            if self._iterative and not lexical:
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
