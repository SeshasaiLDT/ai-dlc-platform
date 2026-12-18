"""Offline world for the Epic AIDLC-10 console services.

Real: contexts, authorization, the initiative registry and validation, tool policy, the approval
service and repository, the workspace service over the DynamoDB adapter double, and the audit
trail. Doubles: DynamoDB (in-process) only.
"""

from datetime import UTC, datetime

from test_gateway import A as GATEWAY_A
from test_gateway import B as GATEWAY_B

from ai_dlc.adapters.approval import InMemoryApprovalRepository, InMemoryHumanIdentityVerifier
from ai_dlc.adapters.audit.dynamodb import DynamoDbAuditStore
from ai_dlc.adapters.authorization import (
    InMemoryAuthorizationAuditSink,
    InMemoryMembershipRepository,
)
from ai_dlc.adapters.authorization.dynamodb import DynamoDbMembershipRepository
from ai_dlc.adapters.authorization.platform_admin_in_memory import (
    InMemoryPlatformAdminRepository,
)
from ai_dlc.adapters.dynamodb.local import LocalDynamoDbClient
from ai_dlc.adapters.dynamodb.schema import table_definition
from ai_dlc.adapters.initiatives import InMemoryInitiativeRepository, InMemoryRegistryEventSink
from ai_dlc.adapters.initiatives.dynamodb import DynamoDbInitiativeRepository
from ai_dlc.adapters.onboarding import DynamoDbOnboardingStore, InMemoryOnboardingStore
from ai_dlc.adapters.tool_policy import InMemoryToolPolicyAuditSink, InMemoryToolPolicyRepository
from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
from ai_dlc.application.approval import ApprovalService
from ai_dlc.application.audit.trail import AuditingApprovalRepository, AuditTrail
from ai_dlc.application.authorization import AuthorizationService, RoleGrant, RolePolicy
from ai_dlc.application.gateway.context import GatewayContextResolver
from ai_dlc.application.initiatives import InitiativeRegistry
from ai_dlc.application.tool_policy import (
    GitOperation,
    GitTarget,
    ToolPolicy,
    ToolPolicyEffect,
    ToolPolicyRequest,
    ToolPolicyService,
)
from ai_dlc.application.workspace.service import WorkspaceService
from ai_dlc.composition.console import build_console_services
from ai_dlc.domain.identity import (
    AdminPermission,
    Capability,
    InitiativeMembership,
    Principal,
    Role,
    ToolPermission,
)
from ai_dlc.domain.initiative import InitiativeProfile
from support.connections import ConnectionParts
from support.operational import TABLE, TickingClock


def writable(profile: InitiativeProfile) -> InitiativeProfile:
    document = profile.model_dump(mode="json")
    document["policies"]["servicenow_write"] = {"enabled": False, "human_approval_required": False}
    document["policies"]["git_write"] = {"enabled": True, "human_approval_required": True}
    for repository in document["integrations"]["git"]["repositories"]:
        repository["access"] = "read_write"
    document["integrations"]["git"]["enabled"] = True
    document["integrations"]["git"]["provider"] = "github"
    return InitiativeProfile.model_validate(document)


A = writable(GATEWAY_A)
B = writable(GATEWAY_B)
ALPHA, BETA = A.initiative.id, B.initiative.id

OWNER = Principal("owner-user", "test")
PEER = Principal("peer-user", "test")
REVIEWER = Principal("reviewer-user", "test")
ADMIN = Principal("admin-user", "test")
VIEWER = Principal("viewer-user", "test")
BETA_ADMIN = Principal("beta-admin", "test")
STRANGER = Principal("stranger-user", "test")
# A platform administrator by trusted deployment configuration; a member of no initiative.
ROOT = Principal("root-user", "test")
NOW = datetime(2026, 12, 2, 9, tzinfo=UTC)


class ConsoleWorld:
    def __init__(self, profiles=(A, B), *, connection_stores=None, durable_configuration=False):
        self.clock = TickingClock()
        self.client = LocalDynamoDbClient(table_definition(TABLE))
        seeded = (
            InitiativeMembership(OWNER.subject_id, ALPHA, (Role.DEVELOPER,)),
            InitiativeMembership(PEER.subject_id, ALPHA, (Role.DEVELOPER,)),
            InitiativeMembership(REVIEWER.subject_id, ALPHA, (Role.REVIEWER,)),
            InitiativeMembership(ADMIN.subject_id, ALPHA, (Role.INITIATIVE_ADMIN,)),
            InitiativeMembership(VIEWER.subject_id, ALPHA, (Role.VIEWER,)),
            InitiativeMembership(BETA_ADMIN.subject_id, BETA, (Role.INITIATIVE_ADMIN,)),
            InitiativeMembership(REVIEWER.subject_id, BETA, (Role.VIEWER,)),
        )
        if durable_configuration:
            # What a deployment with durable configuration composes.
            repository = DynamoDbInitiativeRepository(self.client, TABLE)
            self.memberships = DynamoDbMembershipRepository(self.client, TABLE)
            for membership in seeded:
                self.memberships.put_membership(membership, expected_version=None)
            self.onboarding = DynamoDbOnboardingStore(self.client, TABLE)
        else:
            repository = InMemoryInitiativeRepository()
            self.memberships = InMemoryMembershipRepository(seeded)
            self.onboarding = InMemoryOnboardingStore(repository, self.memberships)
        self.initiatives = InitiativeRegistry(repository, InMemoryRegistryEventSink())
        for profile in profiles:
            self.initiatives.create(profile)
        git = frozenset({ToolPermission.GIT_READ, ToolPermission.GIT_WRITE})
        artifacts = frozenset({ToolPermission.ARTIFACT_READ, ToolPermission.ARTIFACT_WRITE})
        self.roles = RolePolicy(
            (
                RoleGrant(
                    Role.DEVELOPER,
                    capabilities=frozenset(Capability),
                    tool_permissions=git | artifacts,
                ),
                RoleGrant(
                    Role.REVIEWER,
                    tool_permissions=frozenset({ToolPermission.ARTIFACT_READ}),
                    admin_permissions=frozenset({AdminPermission.INITIATIVE_APPROVAL_MANAGE}),
                ),
                RoleGrant(Role.VIEWER, tool_permissions=frozenset({ToolPermission.ARTIFACT_READ})),
                RoleGrant(
                    Role.INITIATIVE_ADMIN,
                    capabilities=frozenset(Capability),
                    tool_permissions=git | artifacts,
                    admin_permissions=frozenset(
                        {
                            AdminPermission.INITIATIVE_POLICY_MANAGE,
                            AdminPermission.INITIATIVE_APPROVAL_MANAGE,
                            AdminPermission.INITIATIVE_MEMBERSHIP_MANAGE,
                        }
                    ),
                ),
                RoleGrant(
                    Role.PLATFORM_ADMIN,
                    admin_permissions=frozenset({AdminPermission.PLATFORM_MANAGE}),
                ),
            )
        )
        self.contexts = GatewayContextResolver(self.initiatives, self.memberships, self.roles)
        self.authorization = AuthorizationService(
            self.memberships,
            self.roles,
            InMemoryAuthorizationAuditSink(),
            platform_admins=InMemoryPlatformAdminRepository(frozenset({ROOT.subject_id})),
        )
        self.audit_store = DynamoDbAuditStore(self.client, TABLE)
        self.audit = AuditTrail(self.audit_store, clock=self.clock)
        self.approval_store = InMemoryApprovalRepository()
        self.approval_repository = AuditingApprovalRepository(self.approval_store, self.audit)
        tool_policy = ToolPolicyService(
            self.authorization,
            InMemoryToolPolicyRepository(
                tuple(
                    ToolPolicy(item, GitOperation.PUSH, ToolPolicyEffect.REQUIRE_APPROVAL)
                    for item in (ALPHA, BETA)
                )
            ),
            InMemoryToolPolicyAuditSink(),
        )
        humans = frozenset(p.subject_id for p in (OWNER, PEER, REVIEWER, ADMIN, VIEWER, BETA_ADMIN))
        self.tool_policy = tool_policy
        self.approvals = ApprovalService(
            tool_policy,
            self.authorization,
            self.approval_repository,
            InMemoryHumanIdentityVerifier(humans),
            clock=self.clock,
        )
        self.parts = ConnectionParts(
            self.authorization,
            self.audit,
            **(connection_stores(self.client) if connection_stores else {}),
        )
        self.workspaces = WorkspaceService(
            self.contexts,
            self.authorization,
            DynamoDbWorkspaceRepository(self.client, TABLE),
            approvals=self.approval_repository,
            clock=self.clock,
            audit=self.audit,
        )
        self.services = build_console_services(
            contexts=self.contexts,
            authorization=self.authorization,
            initiatives=self.initiatives,
            memberships=self.memberships,
            approvals=self.approvals,
            approval_repository=self.approval_repository,
            workspaces=self.workspaces,
            audit=self.audit,
            audit_store=self.audit_store,
            onboarding_store=self.onboarding,
            **self.parts.console_arguments(),
        )

    def request_approval(self, requester=OWNER, initiative=ALPHA, key="req-1", profile=None):
        profile = profile or {ALPHA: A, BETA: B}[initiative]
        repository = profile.integrations.git.repositories[0].id
        return self.approvals.request_approval(
            ToolPolicyRequest(
                requester, initiative, GitOperation.PUSH, GitTarget(repository, "feature/x")
            ),
            profile=profile,
            request_key=key,
            initiative_revision=self.initiatives.get(initiative).current_revision,
        )

    def audit_actions(self, target_type, target_id, initiative):
        page = self.audit_store.list_target(
            initiative, target_type, target_id, limit=50, cursor=None
        )
        return [(e.action, e.actor.id) for e in page.items]
