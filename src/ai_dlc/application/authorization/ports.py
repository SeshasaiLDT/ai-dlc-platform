"""Membership lookup boundary; persistence technology is deliberately unspecified."""

from typing import Protocol

from ai_dlc.domain.identity import InitiativeMembership

from .decisions import AuthorizationAuditEvent


class MembershipRepository(Protocol):
    def get_membership(self, principal_id: str, initiative_id: str) -> InitiativeMembership:
        """Return enabled membership; raise missing or disabled typed errors."""

    def list_memberships(self, principal_id: str) -> tuple[InitiativeMembership, ...]:
        """List all memberships, including disabled, sorted by initiative ID."""


class AuthorizationAuditSink(Protocol):
    def record(self, event: AuthorizationAuditEvent) -> None:
        """Persist one immutable audit-safe decision event or raise."""


class PlatformAdminRepository(Protocol):
    def is_platform_admin(self, principal_id: str) -> bool:
        """Look up global platform-admin assignment independently of memberships."""


class MembershipAdminRepository(MembershipRepository, Protocol):
    """Writable memberships for initiative administration. A deployment supplies a durable one."""

    def list_initiative_memberships(
        self, initiative_id: str
    ) -> tuple[InitiativeMembership, ...]: ...

    def find_membership(
        self, principal_id: str, initiative_id: str
    ) -> InitiativeMembership | None: ...

    def put_membership(self, membership: InitiativeMembership) -> None: ...
