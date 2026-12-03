"""Deterministic in-memory membership adapter for tests and local use."""

from threading import Lock

from ai_dlc.application.authorization.ports import (
    MembershipVersionConflictError,
    VersionedMembership,
)
from ai_dlc.domain.identity import (
    InitiativeMembership,
    MembershipDisabledError,
    MembershipNotFoundError,
)


class InMemoryMembershipRepository:
    def __init__(self, memberships: tuple[InitiativeMembership, ...] = ()) -> None:
        records: dict[tuple[str, str], InitiativeMembership] = {}
        for membership in memberships:
            key = (membership.principal_id, membership.initiative_id)
            if key in records:
                raise ValueError("duplicate principal/initiative membership")
            records[key] = membership
        self._records = records
        # A record's version is 1 until it is changed. Entries outlive their records.
        self._versions: dict[tuple[str, str], int] = {}
        self._lock = Lock()

    def get_membership(self, principal_id: str, initiative_id: str) -> InitiativeMembership:
        membership = self._records.get((principal_id, initiative_id))
        if membership is None:
            raise MembershipNotFoundError(principal_id, initiative_id)
        if not membership.enabled:
            raise MembershipDisabledError(principal_id, initiative_id)
        return membership

    def list_memberships(self, principal_id: str) -> tuple[InitiativeMembership, ...]:
        return tuple(
            sorted(
                (item for item in self._records.values() if item.principal_id == principal_id),
                key=lambda item: item.initiative_id,
            )
        )

    # -- administration (the MembershipAdminRepository port) -----------------------------------

    def list_initiative_memberships(self, initiative_id: str) -> tuple[VersionedMembership, ...]:
        with self._lock:
            found = sorted(
                (m for m in self._records.values() if m.initiative_id == initiative_id),
                key=lambda item: item.principal_id,
            )
            return tuple(self._versioned(m) for m in found)

    def find_membership(self, principal_id: str, initiative_id: str) -> VersionedMembership | None:
        with self._lock:
            membership = self._records.get((principal_id, initiative_id))
            return None if membership is None else self._versioned(membership)

    def put_membership(
        self, membership: InitiativeMembership, *, expected_version: int | None
    ) -> VersionedMembership:
        key = (membership.principal_id, membership.initiative_id)
        with self._lock:
            current = self._version(key) if key in self._records else None
            if current != expected_version:
                raise MembershipVersionConflictError
            self._versions[key] = self._versions.get(key, current or 0) + 1
            self._records[key] = membership
            return self._versioned(membership)

    def _versioned(self, membership: InitiativeMembership) -> VersionedMembership:
        key = (membership.principal_id, membership.initiative_id)
        return VersionedMembership(membership, self._version(key))

    def _version(self, key: tuple[str, str]) -> int:
        return self._versions.get(key, 1)
