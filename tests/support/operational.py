"""Offline composition for Epic AIDLC-8 tests.

Application services, authorization, the initiative registry and the DynamoDB/S3 adapters
are real. Only the AWS clients are in-process doubles.
"""

from datetime import UTC, datetime, timedelta

from test_gateway import A, B

from ai_dlc.adapters.authorization import (
    InMemoryAuthorizationAuditSink,
    InMemoryMembershipRepository,
)
from ai_dlc.adapters.dynamodb.local import LocalDynamoDbClient
from ai_dlc.adapters.dynamodb.schema import table_definition
from ai_dlc.adapters.initiatives import InMemoryInitiativeRepository, InMemoryRegistryEventSink
from ai_dlc.application.authorization import AuthorizationService, RoleGrant, RolePolicy
from ai_dlc.application.gateway.context import GatewayContextResolver
from ai_dlc.application.initiatives import InitiativeRegistry
from ai_dlc.domain.identity import (
    AdminPermission,
    Capability,
    InitiativeMembership,
    Principal,
    Role,
    ToolPermission,
)

TABLE = "aidlc-operational-test"
OWNER = Principal("owner-user", "test")
PEER = Principal("peer-user", "test")
VIEWER = Principal("viewer-user", "test")
ADMIN = Principal("admin-user", "test")
OUTSIDER = Principal("outsider-user", "test")
BOTH = Principal("both-user", "test")
# A member whose role grants nothing at all.
ANALYST = Principal("analyst-user", "test")


class TickingClock:
    """Deterministic clock: every reading is one millisecond after the previous one."""

    def __init__(self, start=datetime(2026, 12, 1, 9, tzinfo=UTC)):
        self.now = start

    def __call__(self):
        self.now += timedelta(milliseconds=1)
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class OperationalWorld:
    def __init__(self, profiles=(A, B)):
        self.clock = TickingClock()
        self.client = LocalDynamoDbClient(table_definition(TABLE))
        self.initiatives = InitiativeRegistry(
            InMemoryInitiativeRepository(), InMemoryRegistryEventSink()
        )
        for profile in profiles:
            self.initiatives.create(profile)
        a, b = A.initiative.id, B.initiative.id
        self.memberships = InMemoryMembershipRepository(
            (
                InitiativeMembership(OWNER.subject_id, a, (Role.DEVELOPER,)),
                InitiativeMembership(PEER.subject_id, a, (Role.DEVELOPER,)),
                InitiativeMembership(VIEWER.subject_id, a, (Role.VIEWER,)),
                InitiativeMembership(ADMIN.subject_id, a, (Role.INITIATIVE_ADMIN,)),
                InitiativeMembership(OUTSIDER.subject_id, b, (Role.DEVELOPER,)),
                InitiativeMembership(BOTH.subject_id, a, (Role.DEVELOPER,)),
                InitiativeMembership(BOTH.subject_id, b, (Role.DEVELOPER,)),
                InitiativeMembership(ANALYST.subject_id, a, (Role.ANALYST,)),
            )
        )
        self.roles = RolePolicy(
            (
                RoleGrant(
                    Role.DEVELOPER,
                    capabilities=frozenset(Capability),
                    tool_permissions=frozenset(
                        {ToolPermission.ARTIFACT_READ, ToolPermission.ARTIFACT_WRITE}
                    ),
                ),
                RoleGrant(Role.VIEWER, tool_permissions=frozenset({ToolPermission.ARTIFACT_READ})),
                RoleGrant(
                    Role.INITIATIVE_ADMIN,
                    tool_permissions=frozenset({ToolPermission.ARTIFACT_READ}),
                    admin_permissions=frozenset(
                        {
                            AdminPermission.INITIATIVE_POLICY_MANAGE,
                            AdminPermission.INITIATIVE_APPROVAL_MANAGE,
                        }
                    ),
                ),
            )
        )
        self.contexts = GatewayContextResolver(self.initiatives, self.memberships, self.roles)
        self.decisions = InMemoryAuthorizationAuditSink()
        self.authorization = AuthorizationService(self.memberships, self.roles, self.decisions)
