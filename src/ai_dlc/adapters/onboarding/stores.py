"""An initiative and its first administrator are created together or not at all.

Onboarding used to be two writes. Between them an initiative existed with no administrator,
and whoever asked next could name a different one. Here the initiative, its first
configuration revision, its directory entry and the administrator's membership are one
conditional write: if any of them already exists nothing is written, so two concurrent
requests cannot both succeed and a failure leaves nothing behind to "finish".
"""

from __future__ import annotations

from threading import Lock

from ai_dlc.adapters.authorization.dynamodb import DynamoDbMembershipRepository
from ai_dlc.adapters.dynamodb.table import OperationalTable, TransactionRejected
from ai_dlc.adapters.initiatives.dynamodb import DynamoDbInitiativeRepository
from ai_dlc.application.initiatives.errors import InitiativeAlreadyExistsError
from ai_dlc.application.initiatives.models import ConfigurationRevision, RegisteredInitiative
from ai_dlc.domain.identity import InitiativeMembership


class OnboardingStorageError(Exception):
    """Content-free: the write failed for a reason other than the initiative existing."""


def _checked(initiative, revision, administrator) -> None:
    if administrator.initiative_id != initiative.id or revision.initiative_id != initiative.id:
        raise ValueError("onboarding records must belong to one initiative")


class DynamoDbOnboardingStore:
    def __init__(self, client, table_name: str) -> None:
        self._table = OperationalTable(client, table_name)
        self._initiatives = DynamoDbInitiativeRepository(client, table_name)
        self._memberships = DynamoDbMembershipRepository(client, table_name)

    def create(
        self,
        initiative: RegisteredInitiative,
        revision: ConfigurationRevision,
        administrator: InitiativeMembership,
    ) -> None:
        _checked(initiative, revision, administrator)
        first = self._initiatives.creation_operations(initiative, revision)
        operations = [*first, *self._memberships.creation_operations(administrator)]
        try:
            self._table.transact(operations)
        except TransactionRejected as error:
            # Any failed condition means something of this initiative is already stored.
            if any(error.failed):
                raise InitiativeAlreadyExistsError(initiative.id) from None
            raise OnboardingStorageError from None
        except Exception:
            raise OnboardingStorageError from None


class InMemoryOnboardingStore:
    """The same guarantee over the in-memory repositories, for tests and local stacks."""

    _lock = Lock()

    def __init__(self, initiatives, memberships) -> None:
        self._initiatives, self._memberships = initiatives, memberships

    def create(
        self,
        initiative: RegisteredInitiative,
        revision: ConfigurationRevision,
        administrator: InitiativeMembership,
    ) -> None:
        _checked(initiative, revision, administrator)
        with self._lock:
            if self._initiatives.find_by_id(initiative.id) is not None or (
                self._memberships.list_initiative_memberships(initiative.id)
            ):
                raise InitiativeAlreadyExistsError(initiative.id)
            self._initiatives.insert_with_revision(initiative, revision)
            try:
                self._memberships.put_membership(administrator, expected_version=None)
            except Exception:
                # Undo the first write: nothing of a failed onboarding may remain.
                with self._initiatives._lock:
                    self._initiatives._records.pop(initiative.id, None)
                    self._initiatives._revisions.pop(initiative.id, None)
                raise OnboardingStorageError from None
