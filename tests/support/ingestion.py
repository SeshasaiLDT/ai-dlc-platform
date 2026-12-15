"""Doubles for the ingestion Lambda: a versioned S3, Cohere Embed v4 on Bedrock, and a world.

No test that uses these touches AWS or a network. ``FakeS3`` keeps every version of every key
and records which version each read asked for. ``FakeCohere`` checks nothing itself: it
records the request body and answers in one of the documented response shapes.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import re
from pathlib import Path
from urllib.parse import quote_plus

from ai_dlc.adapters.knowledge import InMemoryChunkStore
from ai_dlc.deployment.ingestion import build_ingestion_worker, load_ingestion_config
from ai_dlc.deployment.seed import load_seed

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "configs/ingestion/samples"
BUCKET = "aidlc-dev-intake-test"
DOCUMENT_PREFIX = "travel-platform/architecture/"
CODE_PREFIX = "travel-platform/codebase/travel-api/"
ROUTES = [
    {
        "prefix": DOCUMENT_PREFIX,
        "initiative_id": "travel-platform",
        "knowledge_source_id": "architecture",
        "source_class": "design_document",
    },
    {
        "prefix": CODE_PREFIX,
        "initiative_id": "travel-platform",
        "knowledge_source_id": "codebase",
        "source_class": "code",
        "repository": "travel-api",
    },
]
DIMENSIONS = 1024


class ServiceError(Exception):
    """Shaped like botocore's ClientError: the code is all the adapters may read."""

    def __init__(self, code: str) -> None:
        super().__init__(f"An error occurred ({code}): canary-sdk-message")
        self.response = {"Error": {"Code": code}}


def bag_of_words(text: str) -> list[float]:
    """A deterministic unit vector: texts that share words are close by cosine distance."""
    vector = [0.0] * DIMENSIONS
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        vector[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % DIMENSIONS] += 1
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str, str], bytes] = {}
        self.metadata: dict[tuple[str, str, str], dict] = {}
        self.reads: list[tuple[str, str, str]] = []
        self._clock = 0

    def put(self, key: str, body: bytes | str, *, bucket: str = BUCKET, metadata=None) -> dict:
        """Store a new version and return the notification record S3 would send for it."""
        body = body.encode() if isinstance(body, str) else body
        self._clock += 1
        version = f"v{self._clock:04d}.{hashlib.sha256(body).hexdigest()[:20]}"
        self.objects[(bucket, key, version)] = body
        self.metadata[(bucket, key, version)] = metadata or {}
        return {
            "eventVersion": "2.1",
            "eventSource": "aws:s3",
            "awsRegion": "us-east-1",
            "eventName": "ObjectCreated:Put",
            "s3": {
                "bucket": {"name": bucket, "arn": f"arn:aws:s3:::{bucket}"},
                "object": {
                    "key": quote_plus(key, safe="/"),
                    "size": len(body),
                    "eTag": hashlib.md5(body, usedforsecurity=False).hexdigest(),
                    "versionId": version,
                    "sequencer": f"{self._clock:018X}",
                },
            },
        }

    def get_object(self, *, Bucket: str, Key: str, VersionId: str) -> dict:  # noqa: N803
        self.reads.append((Bucket, Key, VersionId))
        body = self.objects.get((Bucket, Key, VersionId))
        if body is None:
            raise ServiceError("NoSuchVersion")
        return {
            "Body": io.BytesIO(body),
            "ContentLength": len(body),
            "VersionId": VersionId,
            "Metadata": self.metadata[(Bucket, Key, VersionId)],
        }


class FakeCohere:
    """``bedrock-runtime`` for ``cohere.embed-v4:0``."""

    def __init__(self, shape: str = "embeddings_by_type") -> None:
        self.shape = shape
        self.requests: list[dict] = []
        self.calls: list[dict] = []
        #: Errors to raise, one per call, before answering normally.
        self.failures: list[Exception] = []
        #: Applied to the vectors of every response (to return a malformed result).
        self.corrupt = None

    def invoke_model(self, *, modelId, contentType, accept, body):  # noqa: N803
        self.calls.append({"modelId": modelId, "contentType": contentType, "accept": accept})
        request = json.loads(body)
        self.requests.append(request)
        if self.failures:
            raise self.failures.pop(0)
        vectors = [bag_of_words(text) for text in request["texts"]]
        if self.corrupt is not None:
            vectors = self.corrupt(vectors)
        if self.shape == "embeddings_by_type":
            embeddings: object = {"float": vectors}
        else:
            embeddings = vectors
        payload = {
            "id": "resp-1",
            "embeddings": embeddings,
            "response_type": self.shape,
            "texts": request["texts"],
        }
        return {"body": io.BytesIO(json.dumps(payload).encode())}


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class Context:
    aws_request_id = "req-1234"

    def __init__(self, remaining_ms: int = 300_000) -> None:
        self._remaining = remaining_ms

    def get_remaining_time_in_millis(self) -> int:
        return self._remaining


def environment(**changes) -> dict[str, str]:
    values = {
        "AIDLC_INGEST_ENVIRONMENT": "dev",
        "AIDLC_INGEST_BUILD_ID": "test-build",
        "AIDLC_INGEST_REGION": "us-east-1",
        "AIDLC_INGEST_INTAKE_BUCKET": BUCKET,
        "AIDLC_INGEST_ROUTES": json.dumps(ROUTES),
        "AIDLC_INGEST_SEED_URI": str(ROOT / "configs/deployments/staging.example.yaml"),
        "AIDLC_INGEST_SECRET_PREFIX": "aidlc",
        "AIDLC_INGEST_CONNECTION_ALIAS": "shared-vector",
        "AIDLC_INGEST_EMBEDDING_MODEL_ID": "cohere.embed-v4:0",
        "AIDLC_INGEST_EMBEDDING_PROFILE": "cohere-embed-v4-1024",
    }
    for name, value in changes.items():
        key = f"AIDLC_INGEST_{name.upper()}"
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value if isinstance(value, str) else json.dumps(value)
    return values


class IngestionWorld:
    """The Lambda's worker over doubles. ``store`` defaults to the in-memory chunk store."""

    def __init__(self, *, store=None, secret_store=None, connect=None, **config) -> None:
        if "chunk_chars" in config:
            config.setdefault("chunk_overlap_chars", 40)
        self.s3, self.bedrock = FakeS3(), FakeCohere()
        self.store = store
        if store is None and secret_store is None:
            self.store = InMemoryChunkStore()
        self._handler = _Lines()
        logger = logging.Logger(f"test.ingestion.{id(self)}")
        logger.addHandler(self._handler)
        self.config = load_ingestion_config(environment(**config))
        self.worker = build_ingestion_worker(
            self.config,
            load_seed(self.config.seed_uri),
            s3_client=self.s3,
            bedrock_runtime=self.bedrock,
            secret_store=secret_store,
            store=self.store,
            connect=connect,
            logger=logger,
        )

    def deliver(self, *records: dict, context=None) -> dict:
        return self.worker({"Records": list(records)}, context or Context())

    def upload(self, key: str, body: bytes | str, **options) -> dict:
        """Put an object and deliver its event. Returns the record, for replays."""
        record = self.s3.put(key, body, **options)
        self.deliver(record)
        return record

    @property
    def raw_log(self) -> str:
        return "\n".join(self._handler.lines)

    @property
    def log(self) -> list[dict]:
        return [json.loads(line) for line in self._handler.lines]

    @property
    def rows(self) -> list[dict]:
        return sorted(self.store.rows, key=lambda row: (row["path"], row["chunk_index"]))


def version_of(record: dict) -> str:
    return record["s3"]["object"]["versionId"]
