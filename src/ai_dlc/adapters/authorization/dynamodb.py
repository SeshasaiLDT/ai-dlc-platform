"""DynamoDB memberships and platform-admin assignments on the operational table.

A membership is two items written in one transaction: the authoritative one in the
initiative's partition, which carries the version every write is conditional on, and a copy in
the principal's platform-scoped partition so a principal's memberships are one consistent
query. Authorization reads use only base-table consistent reads, never an index.
"""

import json

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.table import OperationalTable, StoreUnavailable, TransactionRejected
from ai_dlc.application.authorization.ports import (
    MembershipVersionConflictError,
    VersionedMembership,
)
from ai_dlc.domain.identity import (
    InitiativeMembership,
    MembershipDisabledError,
    MembershipNotFoundError,
)


def _document(membership: InitiativeMembership) -> dict:
    return {
        "principal_id": membership.principal_id,
        "initiative_id": membership.initiative_id,
        "roles": [role.value for role in membership.roles],
        "enabled": membership.enabled,
    }


def _versioned(item: dict) -> VersionedMembership:
    """Strict: a document that does not round-trip or disagrees with its item is refused."""
    try:
        document = json.loads(item["doc"])
        membership = InitiativeMembership(
            document["principal_id"],
            document["initiative_id"],
            tuple(document["roles"]),
            document["enabled"],
        )
        version = item["version"]
        if (
            _document(membership) != document
            or membership.principal_id != item["principal_id"]
            or membership.initiative_id != item["initiative_id"]
            or type(version) is not int
            or version < 1
        ):
            raise ValueError
        return VersionedMembership(membership, version)
    except Exception:
        raise StoreUnavailable from None


def _keys(principal_id: str, initiative_id: str) -> tuple[str, str] | None:
    """None for IDs that cannot form a key: nothing is ever stored under them."""
    try:
        return keys.initiative_members_pk(initiative_id), keys.member_sk(principal_id)
    except ValueError:
        return None


class DynamoDbMembershipRepository:
    def __init__(self, client, table_name: str):
        self._table = OperationalTable(client, table_name)

    def get_membership(self, principal_id: str, initiative_id: str) -> InitiativeMembership:
        found = self.find_membership(principal_id, initiative_id)
        if found is None:
            raise MembershipNotFoundError(principal_id, initiative_id)
        if not found.membership.enabled:
            raise MembershipDisabledError(principal_id, initiative_id)
        return found.membership

    def list_memberships(self, principal_id: str) -> tuple[InitiativeMembership, ...]:
        try:
            partition = keys.principal_memberships_pk(principal_id)
        except ValueError:
            return ()
        found = (
            _versioned(item).membership
            for item in self._table.query_all(partition, prefix=keys.principal_membership_sk())
        )
        return tuple(sorted(found, key=lambda item: item.initiative_id))

    def list_initiative_memberships(self, initiative_id: str) -> tuple[VersionedMembership, ...]:
        try:
            partition = keys.initiative_members_pk(initiative_id)
        except ValueError:
            return ()
        found = (
            _versioned(item) for item in self._table.query_all(partition, prefix=keys.member_sk())
        )
        return tuple(sorted(found, key=lambda item: item.membership.principal_id))

    def find_membership(self, principal_id: str, initiative_id: str) -> VersionedMembership | None:
        key = _keys(principal_id, initiative_id)
        item = self._table.get(*key) if key else None
        if item is None:
            return None
        found = _versioned(item)
        if (found.membership.principal_id, found.membership.initiative_id) != (
            principal_id,
            initiative_id,
        ):
            raise StoreUnavailable
        return found

    def put_membership(
        self, membership: InitiativeMembership, *, expected_version: int | None
    ) -> VersionedMembership:
        """One transaction, conditional on the initiative-side item: absent when
        `expected_version` is None, otherwise at exactly that version. The stored version is
        always the previous one plus one and items are never deleted, so none is reused."""
        if expected_version is not None and (
            type(expected_version) is not int or expected_version < 1
        ):
            raise MembershipVersionConflictError
        version = (expected_version or 0) + 1
        try:
            self._table.transact(self._operations(membership, expected_version))
        except TransactionRejected as error:
            if error.failed[:1] == (True,):
                raise MembershipVersionConflictError from None
            raise StoreUnavailable from None
        return VersionedMembership(membership, version)

    def _operations(self, membership: InitiativeMembership, expected_version: int | None):
        version = (expected_version or 0) + 1
        shared = {
            "initiative_id": membership.initiative_id,
            "principal_id": membership.principal_id,
            "version": version,
            "enabled": membership.enabled,
            "doc": json.dumps(_document(membership), sort_keys=True, separators=(",", ":")),
        }
        condition = (
            (("not_exists", "pk"),)
            if expected_version is None
            else (("exists", "pk"), ("eq", "version", expected_version))
        )
        return [
            self._table.put_op(
                {
                    "pk": keys.initiative_members_pk(membership.initiative_id),
                    "sk": keys.member_sk(membership.principal_id),
                    "entity": "membership",
                    **shared,
                },
                *condition,
            ),
            self._table.put_op(
                {
                    "pk": keys.principal_memberships_pk(membership.principal_id),
                    "sk": keys.principal_membership_sk(membership.initiative_id),
                    "entity": "principal_membership",
                    **shared,
                }
            ),
        ]

    def creation_operations(self, membership: InitiativeMembership) -> list[dict]:
        """The conditional writes of a first membership, for onboarding's single transaction."""
        return self._operations(membership, None)


class DynamoDbPlatformAdminRepository:
    """Global platform administrators: a trusted bootstrap set from deployment configuration,
    plus assignments stored in the `PLATFORM#ADMINS` partition."""

    def __init__(self, client, table_name: str, bootstrap: frozenset[str] = frozenset()):
        ids = frozenset(bootstrap)
        if any(not isinstance(value, str) or not value.strip() for value in ids):
            raise ValueError("platform admin principal IDs must be nonblank")
        self._table = OperationalTable(client, table_name)
        self._bootstrap = ids

    def is_platform_admin(self, principal_id: str) -> bool:
        """Fails closed: any storage failure or malformed item is "not an administrator"."""
        if not isinstance(principal_id, str) or not principal_id.strip():
            return False
        if principal_id in self._bootstrap:
            return True
        try:
            item = self._table.get(keys.PLATFORM_ADMINS_PK, keys.platform_admin_sk(principal_id))
        except Exception:
            return False
        return (
            item is not None
            and item.get("enabled") is True
            and item.get("principal_id") == principal_id
        )

    def grant(self, principal_id: str) -> None:
        self._put(principal_id, True)

    def revoke(self, principal_id: str) -> None:
        """Disables the stored assignment. A bootstrap administrator is removed only by
        changing deployment configuration."""
        self._put(principal_id, False)

    def list(self) -> tuple[str, ...]:
        """Enabled stored assignments, sorted; the bootstrap set is not included."""
        items = self._table.query_all(keys.PLATFORM_ADMINS_PK, prefix=keys.platform_admin_sk())
        return tuple(sorted(item["principal_id"] for item in items if item.get("enabled") is True))

    def _put(self, principal_id: str, enabled: bool) -> None:
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise ValueError("platform admin principal ID must be nonblank")
        self._table.put(
            {
                "pk": keys.PLATFORM_ADMINS_PK,
                "sk": keys.platform_admin_sk(principal_id),
                "entity": "platform_admin",
                "principal_id": principal_id,
                "enabled": enabled,
            }
        )
