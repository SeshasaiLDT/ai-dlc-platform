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
(``build_lexical_statement``): Okapi BM25 computed in SQL from the columns and indexes that
``infrastructure/database/knowledge-lexical.sql`` maintains. It carries exactly the same filters
as the vector statement, and its corpus statistics (chunk count, average length, document
frequency) are those of the chunks the binding's mandatory filters allow and of no others: read
from the stored per-source statistics when the binding allows the whole source, computed inside
the statement when it allows less. Neither candidates nor ranking cross the authorized corpus.

In a hybrid request both legs receive the request's ``Deadline``: no model call, connection or
statement is started after it, and a statement's timeout never exceeds the time left.

The driver and the embedding model are injected. ``pg8000_connect`` and ``query_embedder`` are
the deployed defaults. ``tests/test_pgvector_adapter.py`` checks the statements against a
double; ``tests/test_hybrid_retrieval_postgres.py`` runs both against PostgreSQL with pgvector.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from re import fullmatch
from typing import Protocol

from ai_dlc.application.knowledge.hybrid import LEXICAL_SCOPE_TIMEOUT, Deadline, ScopeDegraded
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


#: The scope the stored statistics describe. Any other mandatory filter narrows it.
_STATISTICS_SCOPE = frozenset({"initiative_id", "knowledge_source_id"})
_BM25_TERM = (
    "{idf} * {tf} * (%s::float8 + 1) / ({tf} + %s::float8 * (1 - %s::float8"
    " + %s::float8 * {length} / GREATEST(c.average_length, 1)))"
)


def lexical_scope_is_filtered(query: PhysicalQuery) -> bool:
    """True when the binding allows less than the whole source the statistics are stored for."""
    return any(name not in _STATISTICS_SCOPE for name, _ in query.required_filters)


def build_lexical_statement(
    query: PhysicalQuery, profile: str, *, max_terms: int = 32
) -> tuple[str, tuple[object, ...]]:
    """Okapi BM25 over the chunks of one authorized scope, as one parameterized statement.

    ``score = sum over question terms of
    idf(t) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))``
    with ``idf(t) = ln(1 + (N - df + 0.5) / (df + 0.5))``, the non-negative form. ``tf`` and
    ``dl`` come from the chunk. ``N``, ``avgdl`` and ``df`` describe the *authorized corpus*:
    the chunks that match every required filter and the embedding profile.

    * The binding allows the whole source: they are read from the statistics rows of this
      initiative, source and profile, and only chunks that contain a question term are read,
      through the GIN index.
    * The binding has further mandatory filters (a repository, a source class): the stored rows
      describe more than the caller may read, so all three are computed in the statement from
      the filtered chunks themselves. Stored statistics are not read at all.

    Caller filters narrow which chunks are returned, never the statistics. The question's terms
    are capped at ``max_terms``, rarest in the authorized corpus first. A term counts once
    however often the question repeats it. The question is tokenized in the database by the
    function that tokenized the chunks.
    """
    required = dict(query.required_filters)
    scope = (required.get("initiative_id"), required.get("knowledge_source_id"), profile)
    if not all(isinstance(item, str) and item for item in scope):
        raise ValueError("an initiative and a source filter are required in every topology")
    if lexical_scope_is_filtered(query):
        return _scoped_lexical_statement(query, profile, max_terms)
    relation = _qualified(query, query.table)
    corpus = _qualified(query, f"{query.table}_lexical_corpus")
    statistics = _qualified(query, f"{query.table}_lexical_terms")
    tokenize, keys = _qualified(query, "lexical_terms"), _qualified(query, "lexical_keys")
    where, values = _filters(query, profile, alias="d.")
    columns = ", ".join(f"d.{_quoted(name)}" for name in _COLUMNS)
    order = ", ".join(f"d.{_quoted(name)}" for name in _TIE_ORDER)
    in_scope = '"initiative_id" = %s AND "knowledge_source_id" = %s AND "embedding_profile" = %s'
    term = _BM25_TERM.format(idf="w.idf", tf="f.tf", length='d."lexical_length"')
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
        f" SELECT sum({term}) AS score"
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


def _scoped_lexical_statement(
    query: PhysicalQuery, profile: str, max_terms: int
) -> tuple[str, tuple[object, ...]]:
    """BM25 whose every statistic is computed from the chunks the required filters allow.

    ``corpus`` counts those chunks and averages their length. ``postings`` holds one row per
    allowed chunk and question term it contains, found through the GIN index; the number of
    rows for a term is its document frequency in the authorized corpus, whatever the caller's
    own filters are. Scores are summed from the same rows for the chunks the caller's filters
    keep. Nothing outside the required filters is read, so nothing outside them can move a
    score. The cost grows with the authorized corpus, and the statement timeout bounds it.
    """
    relation = _qualified(query, query.table)
    tokenize, keys = _qualified(query, "lexical_terms"), _qualified(query, "lexical_keys")
    allowed = [f"d.{_quoted(name)} = %s" for name, _ in query.required_filters]
    allowed.append('d."embedding_profile" = %s')
    allowed_values = [*(value for _, value in query.required_filters), profile]
    wanted, wanted_values = [], []
    for name, value in query.caller_filters:
        if name in _PREFIX_FILTERS:
            wanted.append(f"d.{_quoted(_PREFIX_FILTERS[name])} LIKE %s ESCAPE '\\'")
            wanted_values.append(_like_prefix(value))
        else:
            wanted.append(f"d.{_quoted(name)} = %s")
            wanted_values.append(value)
    in_corpus = " AND ".join(allowed) + ' AND d."lexical_tf" IS NOT NULL'
    eligible = " AND ".join(wanted) if wanted else "TRUE"
    columns = ", ".join(f"d.{_quoted(name)}" for name in _COLUMNS)
    order = ", ".join(f"d.{_quoted(name)}" for name in _TIE_ORDER)
    term = _BM25_TERM.format(idf="w.idf", tf="p.tf", length="p.length")
    sql = (
        "WITH question AS MATERIALIZED ("
        " SELECT coalesce(array_agg(DISTINCT term), '{}'::text[]) AS terms"
        f" FROM unnest({tokenize}(%s)) AS term"
        "), corpus AS MATERIALIZED ("
        " SELECT count(*)::float8 AS n,"
        ' sum(d."lexical_length")::float8 / count(*) AS average_length'
        f" FROM {relation} AS d WHERE {in_corpus} HAVING count(*) > 0"
        "), postings AS MATERIALIZED ("
        ' SELECT d."chunk_id", d."lexical_length"::float8 AS length,'
        f' ({eligible}) AS eligible, term, (d."lexical_tf" ->> term)::float8 AS tf'
        f" FROM {relation} AS d CROSS JOIN question AS q CROSS JOIN LATERAL unnest(q.terms) AS term"
        f' WHERE {in_corpus} AND {keys}(d."lexical_tf") && q.terms'
        ' AND jsonb_exists(d."lexical_tf", term)'
        "), weighted AS MATERIALIZED ("
        " SELECT p.term, ln(1 + (GREATEST(c.n - count(*), 0) + 0.5) / (count(*) + 0.5)) AS idf"
        " FROM postings AS p CROSS JOIN corpus AS c GROUP BY p.term, c.n"
        " ORDER BY 2 DESC, 1 LIMIT %s"
        "), scored AS ("
        f' SELECT p."chunk_id", sum({term}) AS score'
        " FROM postings AS p JOIN weighted AS w ON w.term = p.term CROSS JOIN corpus AS c"
        ' WHERE p.eligible GROUP BY p."chunk_id"'
        "), top_scored AS ("
        # Every chunk that could be among the first top_k, ties at the boundary included, so
        # the tie order below is applied to few rows and decided by their own columns.
        ' SELECT "chunk_id", score FROM ('
        '  SELECT "chunk_id", score, rank() OVER (ORDER BY score DESC) AS place FROM scored'
        " ) AS placed WHERE place <= %s"
        ') SELECT d."content", l.score, ' + columns + f" FROM top_scored AS l JOIN {relation} AS d"
        ' ON d."chunk_id" = l."chunk_id"'
        f" ORDER BY l.score DESC, {order} LIMIT %s"
    )
    parameters = (
        query.query, *allowed_values, *wanted_values, *allowed_values, int(max_terms),
        BM25_K1, BM25_K1, BM25_B, BM25_B, int(query.top_k), int(query.top_k),
    )  # fmt: skip
    return sql, parameters


def _sqlstate(error: BaseException) -> str | None:
    detail = error.args[0] if error.args and isinstance(error.args[0], dict) else {}
    return detail.get("C")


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
        runtime=None,
    ) -> None:
        # ``runtime``: a ConnectionRuntime. With one, every query (semantic and lexical) first
        # asks it whether the knowledge connection is enabled, offered to the initiative and
        # validated, and only then receives the secret. The connection record is read on
        # every query, so disabling it stops the next one even while the secret is cached.
        # Without one (a deployment whose configuration is the seed, which has no connection
        # records) the secret's own initiative list is the only gate, as before.
        self._runtime = runtime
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

    def semantic(
        self, queries: Sequence[PhysicalQuery], *, deadline: Deadline | None = None
    ) -> list[list[Hit]]:
        """Cosine search for one question over several authorized scopes: one embedding.

        With a deadline, the embedding call and each source's query are started only while time
        is left; ``StageExpired`` otherwise.
        """
        if len({query.query for query in queries}) != 1:
            raise ValueError("one question per request")
        for query in queries:
            self._initiative(query)
        if deadline is not None:
            deadline.check()
        vector = self._embedder.embed(queries[0].query)
        return [
            self._hits(
                query, *build_statement(query, vector, self._embedder.profile), deadline=deadline
            )
            for query in queries
        ]

    def lexical(
        self, queries: Sequence[PhysicalQuery], *, deadline: Deadline | None = None
    ) -> list[list[Hit] | ScopeDegraded]:
        """BM25 search for one question over several authorized scopes. No model call.

        A source whose binding narrows the corpus is scored with statistics computed from that
        corpus inside the statement. If that does not finish within the statement timeout the
        source is reported as ``ScopeDegraded`` and gets no lexical candidates; statistics of a
        wider corpus are never used in their place.
        """
        found: list[list[Hit] | ScopeDegraded] = []
        for query in queries:
            statement = build_lexical_statement(
                query, self._embedder.profile, max_terms=self._max_terms
            )
            try:
                found.append(self._hits(query, *statement, lexical=True, deadline=deadline))
            except Exception as error:
                # 57014 query_canceled: the statement timeout.
                if lexical_scope_is_filtered(query) and _sqlstate(error) == "57014":
                    found.append(ScopeDegraded(LEXICAL_SCOPE_TIMEOUT))
                    continue
                raise
        return found

    @staticmethod
    def _initiative(query: PhysicalQuery) -> str:
        initiative = dict(query.required_filters).get("initiative_id")
        if not isinstance(initiative, str):
            raise ValueError("an initiative filter is required in every topology")
        return initiative

    def _hits(
        self,
        query: PhysicalQuery,
        sql: str,
        parameters: tuple,
        *,
        lexical: bool = False,
        deadline: Deadline | None = None,
    ) -> list[Hit]:
        options: dict[str, object] = {}
        if lexical:
            options["lexical"] = True
        if deadline is not None:
            deadline.check()  # no secret is read for a request that has gone
            options["deadline"] = deadline

        def use(secret: ConnectionSecret) -> list[tuple]:
            return self._run(secret, sql, parameters, **options)

        if self._runtime is not None:
            rows = self._runtime.use(
                ResourceType.KNOWLEDGE,
                query.connection_alias,
                initiative_id=self._initiative(query),
                write=False,
                call=lambda _endpoint, secret: use(secret),
            )
        else:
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
        self,
        secret: ConnectionSecret,
        sql: str,
        parameters: tuple,
        *,
        lexical: bool = False,
        deadline: Deadline | None = None,
    ) -> list[tuple]:
        timeout = self._lexical_timeout if lexical else self._timeout
        if deadline is not None:
            # Reading the secret, or re-reading it after a rejected credential, took time.
            deadline.check()
        connection = self._connect(secret)
        try:
            if deadline is not None:
                # So did connecting. Nothing is sent on a connection the request cannot wait
                # for, and the statement gets what is left and no more.
                deadline.check()
                timeout = max(1, min(timeout, int(deadline.remaining() * 1000)))
            cursor = connection.cursor()
            # Read-only, bounded, and (pgvector >= 0.8) keeps scanning the index until enough
            # rows pass the filters instead of returning a short page.
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(f"SET LOCAL statement_timeout = {timeout}")
            if self._iterative and not lexical:
                cursor.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            cursor.execute(sql, parameters)
            rows = [tuple(row) for row in cursor.fetchall()]
            connection.rollback()
            return rows
        finally:
            connection.close()


def pg8000_connect(secret: ConnectionSecret, *, timeout: float = 10):
    """TLS-only connection with the optional ``pg8000`` driver (the ``aws`` extra).

    ``timeout`` bounds connecting and every later wait for the server, in seconds.
    """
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
            timeout=timeout,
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
