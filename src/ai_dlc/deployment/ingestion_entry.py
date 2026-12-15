"""AWS Lambda entry point for knowledge ingestion: ``ai_dlc.deployment.ingestion_entry.handler``.

Invoked asynchronously by S3 ``ObjectCreated`` notifications from the intake bucket.
Composition happens once per execution environment, on the first event, so a configuration
error is a failed invocation (logs, alarm, failure queue) and not an import error.

SDK retries are off for Bedrock: the embedder counts its own attempts against the invocation's
remaining time. Every call is bounded by a connect and a read timeout.
"""

from __future__ import annotations

import os

from .ingestion import IngestionWorker, build_ingestion_worker, load_ingestion_config
from .seed import load_seed

_worker: IngestionWorker | None = None


def _build() -> IngestionWorker:
    import boto3
    from botocore.config import Config

    from ai_dlc.adapters.secrets import SecretsManagerStore

    config = load_ingestion_config(os.environ)

    def client(name: str, *, read_timeout: int, attempts: int):
        return boto3.client(
            name,
            config=Config(
                region_name=config.region,
                connect_timeout=5,
                read_timeout=read_timeout,
                retries={"max_attempts": attempts, "mode": "standard"},
            ),
        )

    s3 = client("s3", read_timeout=30, attempts=3)
    seed = load_seed(config.seed_uri, s3_client=s3)
    return build_ingestion_worker(
        config,
        seed,
        s3_client=s3,
        bedrock_runtime=client(
            "bedrock-runtime", read_timeout=config.embed_timeout_seconds, attempts=1
        ),
        secret_store=SecretsManagerStore(client("secretsmanager", read_timeout=10, attempts=3)),
    )


def handler(event, context=None):
    global _worker
    if _worker is None:
        _worker = _build()
    return _worker(event, context)
