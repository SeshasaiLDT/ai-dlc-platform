"""AWS Lambda entry point for connection validation: ``...connection_validator.handler``.

The one administrative workload that can read a connection secret, kept apart from the
control plane so the function that faces users and holds the platform's configuration rights
never holds a provider credential.

Two functions run this code, each with its own role and network:

* scope ``providers``: GitHub, GitLab, Bitbucket, Jira and ServiceNow. Reads only those
  secret types; reaches the internet; has no route to the database.
* scope ``knowledge``: pgvector. Reads only knowledge secrets; attached to the private
  subnets with a security group the database admits; has no internet route.

What it accepts is deliberately small: ``{"action", "connection_id", "expected_revision"}``
plus ``refresh`` or ``query``/``limit``. It is invoked only by the control plane's role, after
the control plane authorized an administrator, and it trusts nothing else in the event. In
particular it takes no URL, host or secret name. It reads the connection record itself,
refuses if the record is not at ``expected_revision``, and sends the credential only where
the stored settings, the provider's host rules, this deployment's approved hosts and the
secret's own ``allowed_hosts`` all agree. It writes nothing: the control plane records the
result, conditional on the revision that was tested.

Its answer carries a result code, the secret's version id and discovered target names. It
never carries a secret value or a provider's response text, and it logs neither.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from typing import Literal

from ai_dlc.adapters.connections.client import provider_http_client
from ai_dlc.adapters.connections.dynamodb import DynamoDbConnectionRepository
from ai_dlc.adapters.connections.pgvector_probe import PgVectorProbe
from ai_dlc.adapters.connections.probes import attach_live_probes
from ai_dlc.adapters.knowledge.pgvector import pg8000_connect
from ai_dlc.adapters.secrets import SecretsManagerStore
from ai_dlc.application.connections.catalog import default_catalog
from ai_dlc.application.connections.models import ID_PATTERN
from ai_dlc.application.connections.validation import (
    CheckResult,
    CheckUnavailable,
    LocalConnectionChecker,
    StaleCheck,
)
from ai_dlc.application.resource_bindings import ResourceType
from ai_dlc.application.secrets import ConnectionSecrets

from .config import DeploymentConfigError

Scope = Literal["providers", "knowledge"]
SCOPES: dict[str, tuple[ResourceType, ...]] = {
    "providers": (ResourceType.GIT_REPOSITORY, ResourceType.JIRA, ResourceType.SERVICENOW),
    "knowledge": (ResourceType.KNOWLEDGE,),
}
_ID = re.compile(ID_PATTERN)
_UNAVAILABLE = {"status": "unavailable", "code": "validation_unavailable"}


def _document(result: CheckResult) -> dict:
    return {
        "status": "checked",
        "connection_id": result.connection_id,
        "revision": result.revision,
        "endpoint": result.endpoint,
        "error": result.error,
        "secret_version": result.secret_version,
        "targets": [
            {
                "id": str(item.id)[:200],
                "name": str(item.name)[:200],
                "attributes": {
                    str(key)[:40]: str(value)[:200]
                    for key, value in list(item.attributes.items())[:8]
                },
                "writable": bool(item.writable),
            }
            for item in result.targets[:50]
        ],
    }


def build_validator(
    *,
    scope: str,
    connections,
    secret_store,
    environment: str,
    secret_prefix: str = "aidlc",
    connection_hosts=(),
    http_clients=None,
    connect=None,
) -> Callable[[object], dict]:
    """The function's handler over injected stores and network, as a deployment composes it."""
    if scope not in SCOPES:
        raise DeploymentConfigError("AIDLC_DEPLOY_VALIDATOR_SCOPE must be providers or knowledge")
    catalog = default_catalog(allowed_hosts=connection_hosts)
    # Only this scope's probes exist here, and only this scope's secret types are readable:
    # asked about any other connection, the function answers ``probe_not_available``.
    if scope == "providers":
        attach_live_probes(catalog, http_clients or provider_http_client)
    else:
        catalog.attach_probe("pgvector", PgVectorProbe(connect or pg8000_connect))
    secrets = ConnectionSecrets(
        secret_store,
        environment=environment,
        prefix=secret_prefix,
        allowed_types=frozenset(SCOPES[scope]),
    )
    checker = LocalConnectionChecker(connections, secrets, catalog)

    def handle(event: object) -> dict:
        if not isinstance(event, Mapping):
            return dict(_UNAVAILABLE)
        action, connection_id = event.get("action"), event.get("connection_id")
        revision = event.get("expected_revision")
        if (
            action not in ("validate", "discover")
            or not isinstance(connection_id, str)
            or len(connection_id) > 80
            or _ID.fullmatch(connection_id) is None
            or type(revision) is not int
            or revision < 1
        ):
            return dict(_UNAVAILABLE)
        try:
            if action == "validate":
                result = checker.validate(
                    connection_id,
                    expected_revision=revision,
                    refresh=event.get("refresh") is True,
                )
            else:
                query, limit = event.get("query"), event.get("limit")
                if query is not None and (not isinstance(query, str) or len(query) > 200):
                    return dict(_UNAVAILABLE)
                result = checker.discover(
                    connection_id,
                    expected_revision=revision,
                    query=query or None,
                    limit=limit if type(limit) is int else 50,
                )
        except StaleCheck:
            return {"status": "stale"}
        except CheckUnavailable as unavailable:
            return {"status": "unavailable", "code": unavailable.code}
        except Exception:  # noqa: BLE001 - nothing of a failure leaves this function
            return dict(_UNAVAILABLE)
        return _document(result)

    return handle


_handle: Callable[[object], dict] | None = None


def _build() -> Callable[[object], dict]:
    import boto3
    from botocore.config import Config

    environ = os.environ
    region = environ["AIDLC_DEPLOY_REGION"]
    settings = Config(connect_timeout=3, read_timeout=8, retries={"max_attempts": 2})
    hosts = [h.strip() for h in environ.get("AIDLC_DEPLOY_CONNECTION_HOSTS", "").split(",")]
    return build_validator(
        scope=environ.get("AIDLC_DEPLOY_VALIDATOR_SCOPE", ""),
        connections=DynamoDbConnectionRepository(
            boto3.client("dynamodb", region_name=region, config=settings),
            environ["AIDLC_DEPLOY_TABLE_NAME"],
        ),
        secret_store=SecretsManagerStore(
            boto3.client("secretsmanager", region_name=region, config=settings)
        ),
        environment=environ["AIDLC_DEPLOY_ENVIRONMENT"],
        secret_prefix=environ.get("AIDLC_DEPLOY_SECRET_PREFIX", "aidlc"),
        connection_hosts=[h for h in hosts if h],
    )


def handler(event, context=None):
    global _handle
    if _handle is None:
        _handle = _build()
    return _handle(event)
