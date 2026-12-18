"""Strict deployment configuration from ``AIDLC_DEPLOY_*`` environment variables.

Values are trusted deployment configuration written by the infrastructure stack. They are names
and public identifiers only: no credential, connection string or secret value belongs here, and
an unknown ``AIDLC_DEPLOY_*`` variable fails start-up rather than being ignored.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, field_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.knowledge.hybrid import HybridSettings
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
    # "semantic" is vector search alone, as before. "hybrid" adds BM25 and rank fusion, and
    # needs infrastructure/database/knowledge-lexical.sql applied to the knowledge store.
    retrieval_mode: Literal["semantic", "hybrid"] = "semantic"
    # Bedrock reranking model for hybrid retrieval. Unset: the fused order is returned.
    rerank_model_arn: str | None = Field(
        default=None,
        pattern=r"^arn:aws[a-z-]*:bedrock:[a-z0-9-]+:(\d{12})?:"
        r"(foundation-model|inference-profile|application-inference-profile)/[A-Za-z0-9.:_-]{1,128}$",
    )
    # Bounds for hybrid retrieval (JSON object); anything left out keeps its default.
    retrieval_settings: HybridSettings = Field(default_factory=HybridSettings)
    # Where initiatives, memberships, Resource Bindings, connections and model deployments
    # live. "seed": read-only, from the seed document, as before. "dynamodb": durable in the
    # operational table, administered through the console; the seed then only bootstraps
    # records that do not exist yet.
    configuration_store: Literal["seed", "dynamodb"] = "seed"
    # Subjects who are platform administrators from the first request: the explicit bootstrap.
    # They are the identity provider's subject IDs, and this list is the only way in until
    # one of them grants another. Comma-separated.
    platform_admins: frozenset[str] = frozenset()
    # Host names (or parent domains) a connection's URL may point at. Empty: any public HTTPS
    # host. Comma-separated, for example "atlassian.net,service-now.com,api.github.com".
    connection_hosts: frozenset[str] = frozenset()
    # The AgentCore Gateway enterprise tools go through (agent runtimes and gateway targets).
    gateway_url: str | None = Field(default=None, pattern=r"^https://", max_length=512)
    gateway_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,128}$")
    # Target name (Jira, ServiceNow, RemoteGit) -> AgentCore target ID.
    gateway_targets: dict[str, str] = Field(default_factory=dict)
    # The one-use invocation table both sides share.
    invocation_table: str | None = Field(default=None, min_length=3, max_length=255)
    # The functions that test connections: one for provider APIs, one inside the VPC for
    # knowledge stores. Without them the control plane reports validation as unavailable.
    connection_validator: str | None = Field(default=None, max_length=140)
    knowledge_validator: str | None = Field(default=None, max_length=140)
    # Which connections a validation function serves (validation functions only).
    validator_scope: Literal["providers", "knowledge"] | None = None
    # The parameter a gateway target function reads the Gateway's identifiers from.
    gateway_parameter: str | None = Field(default=None, pattern=r"^/[A-Za-z0-9/_.-]{1,200}$")
    # Which target this function serves (gateway target functions only).
    gateway_target: Literal["Jira", "ServiceNow", "RemoteGit"] | None = None

    @field_validator("agent_endpoints")
    @classmethod
    def https(cls, value: dict[Capability, str]) -> dict[Capability, str]:
        if any(not endpoint.startswith("https://") for endpoint in value.values()):
            raise ValueError("agent endpoints must be https")
        return value

    @field_validator("platform_admins")
    @classmethod
    def subjects(cls, value: frozenset[str]) -> frozenset[str]:
        if len(value) > 20 or any(not item or len(item) > 256 for item in value):
            raise ValueError("platform_admins must be at most 20 nonblank subject IDs")
        return value

    @field_validator("connection_hosts")
    @classmethod
    def hosts(cls, value: frozenset[str]) -> frozenset[str]:
        import re

        pattern = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+"
        if any(re.fullmatch(pattern, item) is None for item in value):
            raise ValueError("connection_hosts must be DNS names")
        return value

    @field_validator("gateway_targets")
    @classmethod
    def targets(cls, value: dict[str, str]) -> dict[str, str]:
        if not set(value) <= {"Jira", "ServiceNow", "RemoteGit"}:
            raise ValueError("unknown gateway target")
        return value

    @property
    def gateway_connected(self) -> bool:
        return bool(
            self.gateway_url and self.gateway_id and self.gateway_targets and self.invocation_table
        )

    @field_validator("rerank_model_arn")
    @classmethod
    def reranking_needs_hybrid(cls, value: str | None, info) -> str | None:
        if value is not None and info.data.get("retrieval_mode") != "hybrid":
            raise ValueError("reranking requires hybrid retrieval")
        return value


_JSON_FIELDS = {
    "artifact_buckets",
    "agent_endpoints",
    "agent_runtimes",
    "retrieval_settings",
    "gateway_targets",
}
_LIST_FIELDS = {"oidc_audiences", "platform_admins", "connection_hosts"}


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
