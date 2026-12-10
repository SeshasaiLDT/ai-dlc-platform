"""Strict deployment configuration from ``AIDLC_DEPLOY_*`` environment variables.

Values are trusted deployment configuration written by the infrastructure stack. They are names
and public identifiers only: no credential, connection string or secret value belongs here, and
an unknown ``AIDLC_DEPLOY_*`` variable fails start-up rather than being ignored.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import Field, field_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.domain.identity import Capability

ENV_PREFIX = "AIDLC_DEPLOY_"
_ID = r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$"


class DeploymentConfigError(ValueError):
    """Invalid deployment configuration. Messages name variables, never values."""


class DeploymentConfig(ContractModel):
    # Resource-resolution environment: the name Resource Bindings and secrets are filed under.
    environment: str = Field(pattern=_ID, max_length=40)
    # Identity of the build that is running (image digest or commit), reported for diagnostics.
    build_id: str = Field(default="unknown", pattern=r"^[A-Za-z0-9._:@-]{1,128}$")
    region: str = Field(pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")
    table_name: str = Field(min_length=3, max_length=255)
    payload_bucket: str = Field(min_length=3, max_length=63)
    # Resource Binding bucket alias -> bucket name in this environment.
    artifact_buckets: dict[str, str] = Field(default_factory=dict)
    oidc_issuer: str = Field(pattern=r"^https://")
    oidc_jwks_uri: str = Field(pattern=r"^https://")
    oidc_audiences: frozenset[str] = Field(min_length=1)
    identity_provider: str = Field(default="oidc", pattern=_ID, max_length=40)
    # Trusted seed document: "s3://bucket/key" or a path inside the image.
    seed_uri: str = Field(min_length=1, max_length=1024)
    secret_prefix: str = Field(default="aidlc", pattern=r"^[a-z][a-z0-9-]{0,40}$")
    # Capability -> HTTPS A2A endpoint of its hosted agent (control plane only).
    agent_endpoints: dict[Capability, str] = Field(default_factory=dict)
    # Capability -> AgentCore runtime ID, for health observation (control plane only).
    agent_runtimes: dict[Capability, str] = Field(default_factory=dict)
    # This function's own name, for detached execution (control plane on Lambda only).
    function_name: str | None = Field(default=None, max_length=140)
    embedding_model_id: str | None = Field(default=None, max_length=128)
    embedding_dimensions: int = Field(default=1024, ge=64, le=4096)
    embedding_profile: str = Field(default="titan-v2-1024", max_length=64)

    @field_validator("agent_endpoints")
    @classmethod
    def https(cls, value: dict[Capability, str]) -> dict[Capability, str]:
        if any(not endpoint.startswith("https://") for endpoint in value.values()):
            raise ValueError("agent endpoints must be https")
        return value


_JSON_FIELDS = {"artifact_buckets", "agent_endpoints", "agent_runtimes"}
_LIST_FIELDS = {"oidc_audiences"}


def load_config(environ: Mapping[str, str]) -> DeploymentConfig:
    values: dict[str, Any] = {}
    for key, raw in environ.items():
        if not key.startswith(ENV_PREFIX):
            continue
        name = key[len(ENV_PREFIX) :].lower()
        if name not in DeploymentConfig.model_fields:
            raise DeploymentConfigError(f"unknown configuration variable {key}")
        if name in _JSON_FIELDS:
            try:
                values[name] = json.loads(raw)
            except ValueError:
                raise DeploymentConfigError(f"{key} must be JSON") from None
        elif name in _LIST_FIELDS:
            values[name] = [item.strip() for item in raw.split(",") if item.strip()]
        elif raw != "":
            values[name] = raw
    try:
        return DeploymentConfig.model_validate(values)
    except ValueError as error:
        fields = sorted({".".join(str(p) for p in e["loc"][:1]) for e in error.errors()})
        raise DeploymentConfigError(
            "invalid deployment configuration: "
            + ", ".join(f"{ENV_PREFIX}{name.upper()}" for name in fields)
        ) from None
