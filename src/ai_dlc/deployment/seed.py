"""The trusted seed: who may do what, where things are bound, which models exist.

The platform's registries for initiatives, memberships, role grants, Resource Bindings, model
deployments and capability settings have no durable adapter in this repository yet. Until they
do, a deployment loads them from one reviewed document at start-up, so every execution
environment holds the same state. That makes this configuration **read-only at runtime**: the
composition does not wire the administration or approval operations, which would otherwise
change one process's memory and nothing else.

The document carries aliases and identifiers only. It is validated by the same models the
registries use, so an endpoint, ARN or credential in it is rejected by those models.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.capability_agents.settings import InitiativeCapabilitySettings
from ai_dlc.application.model_registry.models import ModelDeploymentSpec
from ai_dlc.application.resource_bindings import (
    ArtifactStoreBinding,
    GitRepositoryBinding,
    JiraBinding,
    KnowledgeBinding,
    ResourceType,
    ServiceNowBinding,
)
from ai_dlc.application.resource_bindings.models import KnowledgeIsolation, MetadataFilter
from ai_dlc.application.tool_policy import (
    GitOperation,
    JiraOperation,
    ServiceNowOperation,
    ToolPolicy,
    ToolPolicyEffect,
)
from ai_dlc.domain.identity import AdminPermission, Capability, Role, ToolPermission
from ai_dlc.domain.initiative import InitiativeProfile
from ai_dlc.domain.initiative.enums import GitProvider


class SeedMembership(ContractModel):
    subject_id: str = Field(min_length=1, max_length=256)
    initiative_id: str
    roles: tuple[Role, ...] = Field(min_length=1)


class SeedRoleGrant(ContractModel):
    role: Role
    capabilities: frozenset[Capability] = frozenset()
    tool_permissions: frozenset[ToolPermission] = frozenset()
    admin_permissions: frozenset[AdminPermission] = frozenset()


class SeedBinding(ContractModel):
    initiative_id: str
    resource_type: ResourceType
    logical_resource_id: str
    details: dict[str, object]

    def typed(self):
        details = dict(self.details)
        kind = self.resource_type
        if kind is ResourceType.JIRA:
            return JiraBinding(**details)
        if kind is ResourceType.SERVICENOW:
            return ServiceNowBinding(**details)
        if kind is ResourceType.GIT_REPOSITORY:
            details["provider"] = GitProvider(details.get("provider"))
            return GitRepositoryBinding(**details)
        if kind is ResourceType.ARTIFACT_STORE:
            return ArtifactStoreBinding(**details)
        details["isolation"] = KnowledgeIsolation(details.get("isolation"))
        details["mandatory_filters"] = tuple(
            MetadataFilter(**item) for item in details.get("mandatory_filters", ())
        )
        return KnowledgeBinding(**details)


class SeedToolPolicy(ContractModel):
    """One tool-policy rule. Without a rule an enterprise operation is neither offered nor run."""

    initiative_id: str
    tool: Literal["jira", "servicenow", "git"]
    # The operation's value within that tool, for example "read_issue" or "create_pr".
    operation: str
    effect: ToolPolicyEffect
    target_id: str | None = None
    branch_pattern: str | None = None

    def typed(self) -> ToolPolicy:
        kinds = {"jira": JiraOperation, "servicenow": ServiceNowOperation, "git": GitOperation}
        return ToolPolicy(
            self.initiative_id,
            kinds[self.tool](self.operation),
            self.effect,
            self.target_id,
            self.branch_pattern,
        )


class DeploymentSeed(ContractModel):
    initiatives: tuple[InitiativeProfile, ...] = Field(min_length=1)
    memberships: tuple[SeedMembership, ...] = ()
    role_grants: tuple[SeedRoleGrant, ...] = Field(min_length=1)
    resource_bindings: tuple[SeedBinding, ...] = ()
    model_deployments: tuple[ModelDeploymentSpec, ...] = ()
    capability_settings: tuple[InitiativeCapabilitySettings, ...] = ()
    tool_policies: tuple[SeedToolPolicy, ...] = ()

    @model_validator(mode="after")
    def policies_parse(self) -> DeploymentSeed:
        for item in self.tool_policies:
            item.typed()
        return self


def parse_seed(text: str, *, base: Path | None = None) -> DeploymentSeed:
    """``initiative_files`` (paths relative to the seed file) are read only from a local file."""
    document = yaml.safe_load(text)
    if not isinstance(document, dict):
        raise ValueError("seed must be a mapping")
    files = document.pop("initiative_files", ())
    if files:
        if base is None or not isinstance(files, list):
            raise ValueError("initiative_files is only supported in a local seed file")
        inline = list(document.get("initiatives", ()))
        for name in files:
            inline.append(yaml.safe_load((base / str(name)).read_text()))
        document["initiatives"] = inline
    return DeploymentSeed.model_validate(document)


def load_seed(uri: str, *, s3_client=None) -> DeploymentSeed:
    if uri.startswith("s3://"):
        bucket, _, key = uri[5:].partition("/")
        if s3_client is None or not bucket or not key:
            raise ValueError("an S3 client and a bucket/key are required for an s3 seed")
        body = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
        return parse_seed(body.decode())
    path = Path(uri)
    return parse_seed(path.read_text(), base=path.parent)


def render_seed(path: Path) -> str:
    """Validate a seed file and return the single self-contained document to publish."""
    seed = load_seed(str(path))
    return json.dumps(seed.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    """``python -m ai_dlc.deployment.seed <seed.yaml>``: validate, then print the document."""
    import sys

    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print("usage: python -m ai_dlc.deployment.seed <seed.yaml>", file=sys.stderr)
        return 2
    try:
        sys.stdout.write(render_seed(Path(arguments[0])))
    except Exception as error:  # noqa: BLE001 - report the kind of failure, not file content
        print(f"invalid seed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
