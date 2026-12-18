"""AWS Lambda entry point for the control plane: ``ai_dlc.deployment.lambda_entry.handler``.

Composition happens once per execution environment, on the first event, so a configuration
error surfaces as a failed invocation (visible in logs and alarms) rather than at import time.
"""

from __future__ import annotations

import json
import os

from ai_dlc.adapters.orchestrator.lambda_handler import LambdaAdapter

from .agents import boto_clients
from .config import load_config
from .control_plane import build_control_plane
from .platform import AwsClients, build_platform
from .seed import load_seed

#: Operations that drive agent work to completion, and the read that answers the caller meanwhile.
DETACHED = {"task.resume": "task.status"}
_adapter: LambdaAdapter | None = None


def _build() -> LambdaAdapter:
    config = load_config(os.environ)
    names = ["dynamodb", "s3", "bedrock-agentcore-control", "lambda"]
    if config.configuration_store == "dynamodb":
        # Model configuration lists Bedrock's models. No secret client: the control plane
        # never reads a connection secret; the validation functions do.
        names += ["bedrock"]
    made = boto_clients(config.region, *names)
    clients = AwsClients(
        dynamodb=made["dynamodb"],
        s3=made["s3"],
        bedrock=made.get("bedrock"),
        agentcore_control=made["bedrock-agentcore-control"],
        lambda_=made["lambda"],
    )
    seed = load_seed(config.seed_uri, s3_client=clients.s3)
    app = build_control_plane(build_platform(config, seed, clients))
    detach = None
    if config.function_name:

        def detach(event: dict) -> None:
            clients.lambda_.invoke(
                FunctionName=config.function_name,
                InvocationType="Event",
                Payload=json.dumps(event).encode(),
            )

    return LambdaAdapter(app, detach=detach, detached=DETACHED)


def handler(event, context=None):
    global _adapter
    if _adapter is None:
        _adapter = _build()
    return _adapter(event, context)
