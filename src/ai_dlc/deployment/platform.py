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
from ai_dlc.adapters.authorization.dynamodb import (
    DynamoDbMembershipRepository,
    DynamoDbPlatformAdminRepository,
)
from ai_dlc.adapters.authorization.platform_admin_in_memory import (
    InMemoryPlatformAdminRepository,
)
from ai_dlc.adapters.connections.dynamodb import DynamoDbConnectionRepository
from ai_dlc.adapters.initiatives import InMemoryInitiativeRepository, InMemoryRegistryEventSink
from ai_dlc.adapters.initiatives.dynamodb import DynamoDbInitiativeRepository
from ai_dlc.adapters.model_registry import InMemoryModelRegistryRepository
from ai_dlc.adapters.model_registry.dynamodb import DynamoDbModelRegistryRepository
from ai_dlc.adapters.resource_bindings import (
    InMemoryBindingEventSink,
    InMemoryResourceBindingRepository,
)
from ai_dlc.adapters.resource_bindings.dynamodb import DynamoDbResourceBindingRepository
from ai_dlc.adapters.secrets import SecretsManagerStore
from ai_dlc.adapters.tool_policy import InMemoryToolPolicyAuditSink, InMemoryToolPolicyRepository
from ai_dlc.application.authentication import AuthenticationService
from ai_dlc.application.authorization import AuthorizationService, RoleGrant, RolePolicy
from ai_dlc.application.authorization.ports import MembershipVersionConflictError
from ai_dlc.application.capability_agents.settings import StaticCapabilitySettings
from ai_dlc.application.connections.catalog import ConnectionCatalog, default_catalog
from ai_dlc.application.gateway.context import GatewayContextResolver
from ai_dlc.application.initiatives import InitiativeRegistry
from ai_dlc.application.initiatives.errors import InitiativeAlreadyExistsError
from ai_dlc.application.model_registry import ModelRegistryAdmin, ModelRegistryReader
from ai_dlc.application.model_registry.errors import DeploymentExistsError
from ai_dlc.application.resource_bindings import (
    ResourceBindingKey,
    ResourceBindingRegistry,
    ResourceType,
)
from ai_dlc.application.resource_bindings.errors import BindingExistsError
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
    # The Bedrock control-plane API (model inventory); control plane only.
    bedrock: Any | None = None
    agentcore_control: Any | None = None
    lambda_: Any | None = None


class _Stores:
    """The configuration stores of one mode: process-local from the seed, or durable."""

    def __init__(self, config: DeploymentConfig, clients: AwsClients) -> None:
        self.durable = config.configuration_store == "dynamodb"
        if self.durable:
            arguments = (clients.dynamodb, config.table_name)
            self.initiatives = DynamoDbInitiativeRepository(*arguments)
            self.memberships = DynamoDbMembershipRepository(*arguments)
            self.bindings = DynamoDbResourceBindingRepository(*arguments)
            self.models = DynamoDbModelRegistryRepository(*arguments)
            self.connections = DynamoDbConnectionRepository(*arguments)
            self.platform_admins = DynamoDbPlatformAdminRepository(
                *arguments, bootstrap=config.platform_admins
            )
        else:
            self.initiatives = InMemoryInitiativeRepository()
            self.memberships = None  # built from the seed, read-only
            self.bindings = InMemoryResourceBindingRepository()
            self.models = InMemoryModelRegistryRepository()
            self.connections = None
            self.platform_admins = InMemoryPlatformAdminRepository(config.platform_admins)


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
    # ReadOnlyMemberships from the seed, or the durable, administrable repository.
    memberships: Any
    roles: RolePolicy
    contexts: GatewayContextResolver
    authorization: AuthorizationService
    bindings: ResourceBindingRegistry
    tool_policy: ToolPolicyService
    tool_policies: InMemoryToolPolicyRepository
    model_registry: ModelRegistryReader
    settings: StaticCapabilitySettings
    # Set only when configuration is durable (``configuration_store == "dynamodb"``). Their
    # absence is what keeps administration unwired over process-local stores.
    connections: Any | None = None
    connection_catalog: ConnectionCatalog | None = None
    model_admin: ModelRegistryAdmin | None = None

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
    bootstrap: bool = True,
) -> Platform:
    """``bootstrap``: write seed records that do not exist yet (durable configuration only).

    With durable configuration the seed is a starting point, not the truth: a record that is
    already stored is never overwritten by it, so what administrators changed survives a
    restart and a redeployment. Only the control plane bootstraps; agent runtimes and gateway
    targets pass ``bootstrap=False`` and need no write access to configuration.
    """
    stores = _Stores(config, clients)
    create = bootstrap or not stores.durable
    initiative_ids = {profile.initiative.id for profile in seed.initiatives}
    for item in (
        *seed.memberships,
        *seed.resource_bindings,
        *seed.capability_settings,
        *seed.tool_policies,
    ):
        if item.initiative_id not in initiative_ids:
            raise ValueError("seed refers to an initiative it does not define")
    initiatives = InitiativeRegistry(stores.initiatives, InMemoryRegistryEventSink(), clock=clock)
    if create:
        for profile in seed.initiatives:
            try:
                initiatives.create(profile)
            except InitiativeAlreadyExistsError:
                if not stores.durable:
                    raise
    seeded = tuple(
        InitiativeMembership(item.subject_id, item.initiative_id, item.roles)
        for item in seed.memberships
    )
    if stores.durable:
        memberships = stores.memberships
        if create:
            for membership in seeded:
                try:
                    memberships.put_membership(membership, expected_version=None)
                except MembershipVersionConflictError:
                    pass  # already stored, possibly since changed by an administrator
    else:
        memberships = ReadOnlyMemberships(InMemoryMembershipRepository(seeded))
    grants = {
        grant.role: RoleGrant(
            grant.role,
            capabilities=grant.capabilities,
            tool_permissions=grant.tool_permissions,
            admin_permissions=grant.admin_permissions,
        )
        for grant in seed.role_grants
    }
    # Platform administration is a role only the bootstrap list or a stored grant confers;
    # the seed's role grants cannot widen or remove what it means.
    grants[Role.PLATFORM_ADMIN] = RoleGrant(
        Role.PLATFORM_ADMIN, admin_permissions=frozenset({AdminPermission.PLATFORM_MANAGE})
    )
    roles = RolePolicy(tuple(grants.values()))
    contexts = GatewayContextResolver(initiatives, memberships, roles)
    authorization = AuthorizationService(
        memberships,
        roles,
        InMemoryAuthorizationAuditSink(),
        platform_admins=stores.platform_admins,
        clock=clock,
    )
    bindings = ResourceBindingRegistry(
        stores.bindings,
        InMemoryBindingEventSink(),
        environments=frozenset({config.environment}),
        clock=clock,
    )
    if create:
        for item in seed.resource_bindings:
            try:
                bindings.register(
                    ResourceBindingKey(
                        config.environment,
                        item.initiative_id,
                        item.resource_type,
                        item.logical_resource_id,
                    ),
                    item.typed(),
                    correlation_id="deployment-seed",
                )
            except BindingExistsError:
                if not stores.durable:
                    raise
    # Tool policy comes from the reviewed seed. With none seeded, every governed write and
    # enterprise tool is denied, whatever is connected.
    tool_policies = InMemoryToolPolicyRepository(tuple(item.typed() for item in seed.tool_policies))
    tool_policy = ToolPolicyService(authorization, tool_policies, InMemoryToolPolicyAuditSink())

    seeding = AuthorizationService(
        InMemoryMembershipRepository(),
        RolePolicy((grants[Role.PLATFORM_ADMIN],)),
        InMemoryAuthorizationAuditSink(),
        platform_admins=InMemoryPlatformAdminRepository(frozenset({_SEEDER.subject_id})),
        clock=clock,
    )
    admin = ModelRegistryAdmin(stores.models, seeding, clock=clock)
    if create:
        for spec in seed.model_deployments:
            try:
                record = admin.register(_SEEDER, spec, correlation_id="deployment-seed")
            except DeploymentExistsError:
                if not stores.durable:
                    raise
                continue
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
        model_registry=ModelRegistryReader(stores.models),
        settings=StaticCapabilitySettings(seed.capability_settings),
        connections=stores.connections,
        connection_catalog=default_catalog(allowed_hosts=config.connection_hosts)
        if stores.durable
        else None,
        model_admin=ModelRegistryAdmin(stores.models, authorization, clock=clock)
        if stores.durable
        else None,
    )
