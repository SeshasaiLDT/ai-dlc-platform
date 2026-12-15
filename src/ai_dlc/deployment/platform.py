"""State and services shared by the control plane and every agent host.

Both sides build this from the same seed and the same tables, so the control plane and a hosted
agent resolve the same initiative, the same membership and the same Resource Bindings for a
request. Nothing here trusts a request: every object is built from deployment configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ai_dlc.adapters.authentication.oidc import HttpJwksFetcher, OidcJwtProvider
from ai_dlc.adapters.authorization import (
    InMemoryAuthorizationAuditSink,
    InMemoryMembershipRepository,
)
from ai_dlc.adapters.authorization.platform_admin_in_memory import (
    InMemoryPlatformAdminRepository,
)
from ai_dlc.adapters.initiatives import InMemoryInitiativeRepository, InMemoryRegistryEventSink
from ai_dlc.adapters.model_registry import InMemoryModelRegistryRepository
from ai_dlc.adapters.resource_bindings import (
    InMemoryBindingEventSink,
    InMemoryResourceBindingRepository,
)
from ai_dlc.adapters.secrets import SecretsManagerStore
from ai_dlc.adapters.tool_policy import InMemoryToolPolicyAuditSink, InMemoryToolPolicyRepository
from ai_dlc.application.authentication import AuthenticationService
from ai_dlc.application.authorization import AuthorizationService, RoleGrant, RolePolicy
from ai_dlc.application.capability_agents.settings import StaticCapabilitySettings
from ai_dlc.application.gateway.context import GatewayContextResolver
from ai_dlc.application.initiatives import InitiativeRegistry
from ai_dlc.application.model_registry import ModelRegistryAdmin, ModelRegistryReader
from ai_dlc.application.resource_bindings import (
    ResourceBindingKey,
    ResourceBindingRegistry,
    ResourceType,
)
from ai_dlc.application.secrets import ConnectionSecrets
from ai_dlc.application.tool_policy import ToolPolicyService
from ai_dlc.domain.identity import AdminPermission, InitiativeMembership, Principal, Role

from .config import DeploymentConfig
from .seed import DeploymentSeed

# Used once, in process, to load model deployments through the audited registry API.
_SEEDER = Principal("deployment-seed", "system")


@dataclass(frozen=True)
class AwsClients:
    """boto3 low-level clients, built by the entry point with the workload's own role."""

    dynamodb: Any
    s3: Any
    secretsmanager: Any | None = None
    bedrock_runtime: Any | None = None
    # bedrock-runtime with retrieval's own short timeouts, for query embeddings.
    bedrock_retrieval: Any | None = None
    # The Bedrock Rerank API; built only when a reranking model is configured.
    bedrock_agent_runtime: Any | None = None
    agentcore_control: Any | None = None
    lambda_: Any | None = None


class ReadOnlyMemberships:
    """The membership read port only. Its absence of a write method is the point."""

    def __init__(self, repository: InMemoryMembershipRepository) -> None:
        self._repository = repository

    def get_membership(self, principal_id: str, initiative_id: str) -> InitiativeMembership:
        return self._repository.get_membership(principal_id, initiative_id)

    def list_memberships(self, principal_id: str) -> tuple[InitiativeMembership, ...]:
        return self._repository.list_memberships(principal_id)


@dataclass(frozen=True)
class Platform:
    config: DeploymentConfig
    seed: DeploymentSeed
    clients: AwsClients
    authentication: AuthenticationService
    initiatives: InitiativeRegistry
    memberships: ReadOnlyMemberships
    roles: RolePolicy
    contexts: GatewayContextResolver
    authorization: AuthorizationService
    bindings: ResourceBindingRegistry
    tool_policy: ToolPolicyService
    tool_policies: InMemoryToolPolicyRepository
    model_registry: ModelRegistryReader
    settings: StaticCapabilitySettings

    def secrets(self, *allowed: ResourceType) -> ConnectionSecrets:
        """Credentials for the named Resource Binding types only; none means none."""
        if self.clients.secretsmanager is None:
            raise RuntimeError("no secret store is configured for this workload")
        return ConnectionSecrets(
            SecretsManagerStore(self.clients.secretsmanager),
            environment=self.config.environment,
            prefix=self.config.secret_prefix,
            allowed_types=frozenset(allowed),
        )


def build_platform(
    config: DeploymentConfig,
    seed: DeploymentSeed,
    clients: AwsClients,
    *,
    jwks=None,
    clock=lambda: datetime.now(UTC),
) -> Platform:
    initiative_ids = {profile.initiative.id for profile in seed.initiatives}
    initiatives = InitiativeRegistry(
        InMemoryInitiativeRepository(), InMemoryRegistryEventSink(), clock=clock
    )
    for profile in seed.initiatives:
        initiatives.create(profile)
    for item in (*seed.memberships, *seed.resource_bindings, *seed.capability_settings):
        if item.initiative_id not in initiative_ids:
            raise ValueError("seed refers to an initiative it does not define")
    memberships = ReadOnlyMemberships(
        InMemoryMembershipRepository(
            tuple(
                InitiativeMembership(item.subject_id, item.initiative_id, item.roles)
                for item in seed.memberships
            )
        )
    )
    roles = RolePolicy(
        tuple(
            RoleGrant(
                grant.role,
                capabilities=grant.capabilities,
                tool_permissions=grant.tool_permissions,
                admin_permissions=grant.admin_permissions,
            )
            for grant in seed.role_grants
        )
    )
    contexts = GatewayContextResolver(initiatives, memberships, roles)
    authorization = AuthorizationService(
        memberships, roles, InMemoryAuthorizationAuditSink(), clock=clock
    )
    bindings = ResourceBindingRegistry(
        InMemoryResourceBindingRepository(),
        InMemoryBindingEventSink(),
        environments=frozenset({config.environment}),
        clock=clock,
    )
    for item in seed.resource_bindings:
        bindings.register(
            ResourceBindingKey(
                config.environment, item.initiative_id, item.resource_type, item.logical_resource_id
            ),
            item.typed(),
            correlation_id="deployment-seed",
        )
    # No tool policy is seeded: every governed write and enterprise tool is denied until a
    # durable policy store and the connectors behind it exist.
    tool_policies = InMemoryToolPolicyRepository(())
    tool_policy = ToolPolicyService(authorization, tool_policies, InMemoryToolPolicyAuditSink())

    repository = InMemoryModelRegistryRepository()
    seeding = AuthorizationService(
        InMemoryMembershipRepository(),
        RolePolicy(
            (
                RoleGrant(
                    Role.PLATFORM_ADMIN,
                    admin_permissions=frozenset({AdminPermission.PLATFORM_MANAGE}),
                ),
            )
        ),
        InMemoryAuthorizationAuditSink(),
        platform_admins=InMemoryPlatformAdminRepository(frozenset({_SEEDER.subject_id})),
        clock=clock,
    )
    admin = ModelRegistryAdmin(repository, seeding, clock=clock)
    for spec in seed.model_deployments:
        record = admin.register(_SEEDER, spec, correlation_id="deployment-seed")
        admin.enable(
            _SEEDER,
            spec.deployment_id,
            expected_revision=record.revision,
            correlation_id="deployment-seed",
        )

    provider = OidcJwtProvider(
        issuer=config.oidc_issuer,
        audiences=config.oidc_audiences,
        jwks=jwks or HttpJwksFetcher(config.oidc_jwks_uri),
        provider=config.identity_provider,
    )
    return Platform(
        config=config,
        seed=seed,
        clients=clients,
        authentication=AuthenticationService(provider),
        initiatives=initiatives,
        memberships=memberships,
        roles=roles,
        contexts=contexts,
        authorization=authorization,
        bindings=bindings,
        tool_policy=tool_policy,
        tool_policies=tool_policies,
        model_registry=ModelRegistryReader(repository),
        settings=StaticCapabilitySettings(seed.capability_settings),
    )
