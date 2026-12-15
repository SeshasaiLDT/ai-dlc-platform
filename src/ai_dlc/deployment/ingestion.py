"""The knowledge ingestion worker, composed for AWS Lambda behind S3 event notifications.

Configuration is ``AIDLC_INGEST_*`` environment variables written by the infrastructure stack:
names and identifiers only, never a credential. An unknown variable fails start-up.

Routes are checked against the trusted seed before the first event is handled: the initiative
exists, the logical knowledge source is enabled in its profile, a code route's repository is
one of the initiative's repositories, and the source's Resource Binding says where the chunks
live. The physical table therefore comes from the same binding retrieval reads through, and a
route that the platform could never read back is refused at start-up, not discovered later.

Per record the worker writes one JSON log line: identifiers, outcome, counts and stage
timings. Document text, vectors and credentials never reach a log.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable, Mapping
from time import monotonic
from typing import Any
from urllib.parse import unquote_plus

from pydantic import Field, ValidationError

from ai_dlc.adapters.knowledge.cohere import DIMENSIONS, MODEL_ID, PROFILE
from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.knowledge.ingestion import (
    ChunkLocation,
    IngestionResult,
    IngestionRoute,
    IngestionService,
    IngestionSettings,
    ObjectEvent,
    ResolvedRoute,
    RouteTable,
)
from ai_dlc.application.resource_bindings import KnowledgeBinding, ResourceType
from ai_dlc.application.secrets import ConnectionSecret, SecretStore
from ai_dlc.application.secrets.models import parse_secret

from .seed import DeploymentSeed

ENV_PREFIX = "AIDLC_INGEST_"
_ID = r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$"
#: Seconds kept back from the invocation's time limit for validation and the publish.
PUBLISH_RESERVE_SECONDS = 45.0


class IngestionConfigError(ValueError):
    """Invalid ingestion configuration. Messages name variables and rules, never values."""


class IngestionIncomplete(RuntimeError):
    """At least one record failed for a reason a retry may fix. Raised so the event is retried."""


class IngestionConfig(ContractModel):
    environment: str = Field(pattern=_ID, max_length=40)
    build_id: str = Field(default="unknown", pattern=r"^[A-Za-z0-9._:@-]{1,128}$")
    region: str = Field(pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")
    intake_bucket: str = Field(min_length=3, max_length=63)
    routes: tuple[IngestionRoute, ...] = Field(min_length=1, max_length=64)
    # Trusted seed document: "s3://bucket/key" or a path inside the image.
    seed_uri: str = Field(min_length=1, max_length=1024)
    secret_prefix: str = Field(default="aidlc", pattern=r"^[a-z][a-z0-9-]{0,40}$")
    # The knowledge connection this worker writes to. Every route's binding must use it.
    connection_alias: str = Field(pattern=_ID, max_length=80)
    embedding_model_id: str = Field(default=MODEL_ID, min_length=1, max_length=256)
    embedding_profile: str = Field(default=PROFILE, min_length=1, max_length=64)
    chunk_chars: int = IngestionSettings.model_fields["chunk_chars"].default
    chunk_overlap_chars: int = IngestionSettings.model_fields["chunk_overlap_chars"].default
    max_object_bytes: int = IngestionSettings.model_fields["max_object_bytes"].default
    max_chunks: int = IngestionSettings.model_fields["max_chunks"].default
    embed_batch_size: int = IngestionSettings.model_fields["embed_batch_size"].default
    embed_max_attempts: int = Field(default=4, ge=1, le=6)
    embed_timeout_seconds: int = Field(default=30, ge=5, le=120)
    statement_timeout_ms: int = Field(default=30_000, ge=1_000, le=120_000)

    @property
    def settings(self) -> IngestionSettings:
        return IngestionSettings(
            chunk_chars=self.chunk_chars,
            chunk_overlap_chars=self.chunk_overlap_chars,
            max_object_bytes=self.max_object_bytes,
            max_chunks=self.max_chunks,
            embed_batch_size=self.embed_batch_size,
        )

    @property
    def writer_secret_name(self) -> str:
        """Outside ``.../connections/``, which is the only path agent roles can read."""
        return writer_secret_name(self.secret_prefix, self.environment, self.connection_alias)


def writer_secret_name(prefix: str, environment: str, connection_alias: str) -> str:
    return f"{prefix}/{environment}/ingestion/knowledge-writer/{connection_alias}"


def load_ingestion_config(environ: Mapping[str, str]) -> IngestionConfig:
    values: dict[str, Any] = {}
    for key, raw in environ.items():
        if not key.startswith(ENV_PREFIX):
            continue
        name = key[len(ENV_PREFIX) :].lower()
        if name not in IngestionConfig.model_fields:
            raise IngestionConfigError(f"unknown configuration variable {key}")
        if name == "routes":
            try:
                values[name] = json.loads(raw)
            except ValueError:
                raise IngestionConfigError(f"{key} must be JSON") from None
        elif raw != "":
            values[name] = raw
    try:
        config = IngestionConfig.model_validate(values)
        config.settings  # noqa: B018 - the bounds that span two variables
    except ValidationError as error:
        # The one rule that spans two variables is reported against the overlap.
        fields = sorted(
            {
                str(item["loc"][0]) if item["loc"] else "chunk_overlap_chars"
                for item in error.errors()
            }
        )
        raise IngestionConfigError(
            "invalid ingestion configuration: "
            + ", ".join(f"{ENV_PREFIX}{name.upper()}" for name in fields)
        ) from None
    return config


def resolve_routes(config: IngestionConfig, seed: DeploymentSeed) -> RouteTable:
    """Bind every configured route to the trusted seed, or refuse to start."""
    profiles = {profile.initiative.id: profile for profile in seed.initiatives}
    bindings = {
        (item.initiative_id, item.logical_resource_id): item
        for item in seed.resource_bindings
        if item.resource_type is ResourceType.KNOWLEDGE
    }
    resolved = []
    for route in config.routes:
        profile = profiles.get(route.initiative_id)
        if profile is None:
            raise IngestionConfigError("a route names an initiative the seed does not define")
        sources = {source.id for source in profile.knowledge.sources if source.enabled}
        if route.knowledge_source_id not in sources:
            raise IngestionConfigError("a route names a knowledge source that is not enabled")
        repositories = {repository.id for repository in profile.integrations.git.repositories}
        if route.repository is not None and route.repository not in repositories:
            raise IngestionConfigError("a route names a repository the initiative does not have")
        binding = bindings.get((route.initiative_id, route.knowledge_source_id))
        details = binding.typed() if binding is not None else None
        if not isinstance(details, KnowledgeBinding):
            raise IngestionConfigError("a route's knowledge source has no Resource Binding")
        if details.connection_alias != config.connection_alias:
            raise IngestionConfigError(
                "a route's binding uses a connection this worker cannot write"
            )
        # A chunk this worker writes must pass every filter retrieval will apply to the source.
        written = {
            "initiative_id": route.initiative_id,
            "knowledge_source_id": route.knowledge_source_id,
            "source_class": route.source_class,
            "repository": route.repository,
            "embedding_profile": config.embedding_profile,
        }
        for item in details.mandatory_filters:
            if written.get(item.field) != item.value:
                raise IngestionConfigError("a route cannot satisfy its binding's mandatory filters")
        resolved.append(ResolvedRoute(route, ChunkLocation(details.table, details.namespace)))
    try:
        return RouteTable(resolved)
    except ValueError:
        raise IngestionConfigError("ingestion route prefixes must not overlap") from None


def writer_credential(store: SecretStore, name: str) -> Callable[[bool], ConnectionSecret]:
    """The writer's secret, read on first use and again only when the database rejects it."""
    held: list[ConnectionSecret] = []

    def credential(refresh: bool = False) -> ConnectionSecret:
        if refresh or not held:
            held[:] = [parse_secret(store.get(name))]
        return held[0]

    return credential


def parse_records(event: object) -> list[ObjectEvent | None]:
    """S3 notification records. ``None`` marks a record that is not a created object."""
    records = event.get("Records") if isinstance(event, dict) else None
    if not isinstance(records, list):
        return []
    parsed: list[ObjectEvent | None] = []
    for record in records:
        try:
            if record["eventSource"] != "aws:s3" or not str(record["eventName"]).startswith(
                "ObjectCreated:"
            ):
                raise KeyError
            item = record["s3"]["object"]
            size = item.get("size")
            parsed.append(
                ObjectEvent(
                    bucket=str(record["s3"]["bucket"]["name"]),
                    # Keys arrive URL-encoded, with "+" for a space.
                    key=unquote_plus(str(item["key"])),
                    version_id=item.get("versionId"),
                    sequencer=item.get("sequencer"),
                    size=size if isinstance(size, int) and not isinstance(size, bool) else None,
                )
            )
        except (KeyError, TypeError, AttributeError):
            parsed.append(None)
    return parsed


def _stdout_logger() -> logging.Logger:
    logger = logging.getLogger("ai_dlc.ingestion")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


class IngestionWorker:
    def __init__(
        self,
        service: IngestionService,
        *,
        environment: str,
        build_id: str,
        embedding_profile: str,
        logger: logging.Logger | None = None,
        timer: Callable[[], float] = monotonic,
    ) -> None:
        self._service, self._timer = service, timer
        self._static = {
            "environment": environment,
            "build_id": build_id,
            "embedding_profile": embedding_profile,
        }
        self._logger = logger or _stdout_logger()

    def __call__(self, event: object, context: object = None) -> dict:
        request_id = getattr(context, "aws_request_id", None)
        remaining = getattr(context, "get_remaining_time_in_millis", None)
        deadline = None
        if callable(remaining):
            deadline = self._timer() + remaining() / 1000 - PUBLISH_RESERVE_SECONDS
        counts: dict[str, int] = {}
        for record in parse_records(event):
            if record is None:
                counts["ignored"] = counts.get("ignored", 0) + 1
                self._log(
                    {"outcome": "ignored", "reason": "not_an_object_created_record"}, request_id
                )
                continue
            result = self._service.ingest(record, deadline=deadline)
            counts[result.outcome] = counts.get(result.outcome, 0) + 1
            self._log(self._line(record, result), request_id)
        if counts.get("failed"):
            # Asynchronous invocation: Lambda retries, then sends the event to the failure queue.
            raise IngestionIncomplete(f"{counts['failed']} record(s) failed")
        return {"records": sum(counts.values()), "outcomes": counts}

    @staticmethod
    def _line(record: ObjectEvent, result: IngestionResult) -> dict:
        line = {
            "ingestion_id": result.ingestion_id,
            "outcome": result.outcome,
            "reason": result.reason,
            "initiative_id": result.initiative_id,
            "knowledge_source_id": result.knowledge_source_id,
            "source_class": result.source_class,
            "chunk_count": result.chunk_count,
            "object_bytes": result.object_bytes,
            # Where the object is, never what is in it.
            "object_key": record.key[:1024],
            "object_version": (record.version_id or "")[:512] or None,
            **result.timings,
        }
        return {name: value for name, value in line.items() if value is not None}

    def _log(self, line: dict, request_id: object) -> None:
        line = {"message": "knowledge.ingestion", **self._static, **line}
        if isinstance(request_id, str):
            line["request_id"] = request_id
        level = logging.ERROR if line["outcome"] == "failed" else logging.INFO
        if line["outcome"] in ("rejected", "ignored"):
            level = logging.WARNING
        self._logger.log(level, json.dumps(line, sort_keys=True, separators=(",", ":")))


def build_ingestion_worker(
    config: IngestionConfig,
    seed: DeploymentSeed,
    *,
    s3_client,
    bedrock_runtime,
    secret_store: SecretStore | None = None,
    store=None,
    connect=None,
    logger: logging.Logger | None = None,
) -> IngestionWorker:
    """``store`` replaces PostgreSQL (tests, local runs); otherwise a secret store is required."""
    from ai_dlc.adapters.knowledge import (
        CohereDocumentEmbedder,
        PgVectorChunkStore,
        S3ObjectReader,
        pg8000_connect,
    )

    routes = resolve_routes(config, seed)
    if store is None:
        if secret_store is None:
            raise IngestionConfigError("a secret store is required for the knowledge writer")
        store = PgVectorChunkStore(
            writer_credential(secret_store, config.writer_secret_name),
            connect or pg8000_connect,
            statement_timeout_ms=config.statement_timeout_ms,
        )
    embedder = CohereDocumentEmbedder(
        bedrock_runtime,
        model_id=config.embedding_model_id,
        profile=config.embedding_profile,
        max_attempts=config.embed_max_attempts,
    )
    assert embedder.dimensions == DIMENSIONS
    service = IngestionService(
        routes,
        S3ObjectReader(s3_client),
        embedder,
        store,
        config.settings,
        bucket=config.intake_bucket,
    )
    return IngestionWorker(
        service,
        environment=config.environment,
        build_id=config.build_id,
        embedding_profile=config.embedding_profile,
        logger=logger,
    )
