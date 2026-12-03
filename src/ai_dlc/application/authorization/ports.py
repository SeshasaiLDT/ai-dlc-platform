"""Membership lookup boundary; persistence technology is deliberately unspecified."""

from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class VersionedMembership:
    membership: InitiativeMembership
    version: int


class MembershipVersionConflictError(Exception):
    """The stored membership is not in the state the write required. Nothing was written."""


class MembershipAdminRepository(MembershipRepository, Protocol):
    """Writable memberships for initiative administration. A deployment supplies a durable one.

    Every adapter must keep this conditional-write contract:

    * ``put_membership`` compares and writes in one atomic step (for DynamoDB, a condition
      expression on the item being written), never a read followed by a write.
    * ``expected_version=None`` writes only if no membership exists for the key.
    * Otherwise it writes only if the stored version equals ``expected_version``.
    * A failed condition raises ``MembershipVersionConflictError`` and changes nothing.
    * Every successful write stores a version greater than all earlier versions of that key,
      even when the content equals an earlier state, so an old edit never becomes valid again.
      Versions are persisted with the record and never reused, including after removal.
    * Any other failure may leave the outcome unknown; the caller re-reads before retrying.
    """

    def list_initiative_memberships(
        self, initiative_id: str
    ) -> tuple[VersionedMembership, ...]: ...

    def find_membership(
        self, principal_id: str, initiative_id: str
    ) -> VersionedMembership | None: ...

    def put_membership(
        self, membership: InitiativeMembership, *, expected_version: int | None
    ) -> VersionedMembership: ...
