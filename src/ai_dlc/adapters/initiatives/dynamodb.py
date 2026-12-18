"""DynamoDB initiative registry: current registration plus append-only revisions.

Each initiative owns one partition holding its current record (`META`) and one immutable item
per configuration revision. A platform-scoped directory partition holds one small item per
initiative, written in the registration transaction, so `list_all` never scans.

Every write is conditional on the current record's `version`, an integer that increases on
each successful write. `expected_current` is compared with the record read at that version,
and the write commits only if the version is still the one read.
"""

import json
from datetime import datetime

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.schema import MAX_ITEM_BYTES
from ai_dlc.adapters.dynamodb.table import (
    ConditionFailed,
    OperationalTable,
    StoreUnavailable,
    TransactionRejected,
    encode,
)
from ai_dlc.application.initiatives.errors import (
    InitiativeAlreadyExistsError,
    InitiativeNotFoundError,
    InitiativeRegistryError,
    InitiativeRevisionConflictError,
)
from ai_dlc.application.initiatives.models import (
    ConfigurationRevision,
    ConfigurationRevisionReason,
    InitiativeStatus,
    RegisteredInitiative,
)
from ai_dlc.domain.initiative import InitiativeProfile


class InitiativeDocumentTooLargeError(InitiativeRegistryError):
    """The profile cannot be stored in one item. Nothing was written."""

    def __init__(self, initiative_id: str) -> None:
        super().__init__(f"initiative '{initiative_id}' profile is too large to store")


def _dump(document: dict) -> str:
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


def _registration_fields(initiative: RegisteredInitiative) -> dict:
    return {
        "status": initiative.status.value,
        "created_at": initiative.created_at.isoformat(),
        "updated_at": initiative.updated_at.isoformat(),
        "current_revision": initiative.current_revision,
    }


def _revision_fields(revision: ConfigurationRevision) -> dict:
    return {
        "initiative_id": revision.initiative_id,
        "revision": revision.revision,
        "created_at": revision.created_at.isoformat(),
        "reason": revision.reason.value,
        "source_revision": revision.source_revision,
    }


def _parse(item: dict, fields, build):
    """Strict: the stored document must have exactly the expected shape and round-trip."""
    try:
        document = json.loads(item["doc"])
        profile = InitiativeProfile.model_validate(document.pop("profile"))
        parsed = build(profile, document)
        if fields(parsed) != document or parsed.profile.initiative.id != item["initiative_id"]:
            raise ValueError
        return parsed
    except Exception:
        raise StoreUnavailable from None


def _registration(item: dict) -> RegisteredInitiative:
    return _parse(
        item,
        _registration_fields,
        lambda profile, doc: RegisteredInitiative(
            profile,
            InitiativeStatus(doc["status"]),
            datetime.fromisoformat(doc["created_at"]),
            datetime.fromisoformat(doc["updated_at"]),
            doc["current_revision"],
        ),
    )


def _revision(item: dict) -> ConfigurationRevision:
    return _parse(
        item,
        _revision_fields,
        lambda profile, doc: ConfigurationRevision(
            doc["initiative_id"],
            doc["revision"],
            profile,
            datetime.fromisoformat(doc["created_at"]),
            ConfigurationRevisionReason(doc["reason"]),
            doc["source_revision"],
        ),
    )


def _fits(item: dict, initiative_id: str) -> dict:
    # Deliberately conservative (JSON-encoded size, which over-counts DynamoDB's own measure).
    if len(json.dumps(encode(item), separators=(",", ":")).encode()) > MAX_ITEM_BYTES:
        raise InitiativeDocumentTooLargeError(initiative_id)
    return item


def _current_item(initiative: RegisteredInitiative, version: int) -> dict:
    document = {"profile": initiative.profile.model_dump(mode="json")}
    return _fits(
        {
            "pk": keys.initiative_config_pk(initiative.id),
            "sk": keys.META,
            "entity": "initiative",
            "initiative_id": initiative.id,
            "version": version,
            "revision": initiative.current_revision,
            "status": initiative.status.value,
            "doc": _dump(document | _registration_fields(initiative)),
        },
        initiative.id,
    )


def _revision_item(revision: ConfigurationRevision) -> dict:
    document = {"profile": revision.profile.model_dump(mode="json")}
    return _fits(
        {
            "pk": keys.initiative_config_pk(revision.initiative_id),
            "sk": keys.initiative_revision_sk(revision.revision),
            "entity": "initiative_revision",
            "initiative_id": revision.initiative_id,
            "revision": revision.revision,
            "doc": _dump(document | _revision_fields(revision)),
        },
        revision.initiative_id,
    )


def _directory_item(initiative_id: str) -> dict:
    return {
        "pk": keys.INITIATIVE_DIRECTORY_PK,
        "sk": keys.initiative_directory_sk(initiative_id),
        "entity": "initiative_directory",
        "initiative_id": initiative_id,
    }


def _partition(initiative_id: str) -> str | None:
    """None for an ID that cannot be a key: nothing is ever stored under it."""
    try:
        return keys.initiative_config_pk(initiative_id)
    except ValueError:
        return None


class DynamoDbInitiativeRepository:
    def __init__(self, client, table_name: str):
        self._table = OperationalTable(client, table_name)

    def _read(self, initiative_id: str) -> tuple[RegisteredInitiative, int] | None:
        partition = _partition(initiative_id)
        item = self._table.get(partition, keys.META) if partition else None
        return (_registration(item), item["version"]) if item else None

    def _require(self, initiative_id: str) -> tuple[RegisteredInitiative, int]:
        found = self._read(initiative_id)
        if found is None:
            raise InitiativeNotFoundError(initiative_id)
        return found

    def insert(self, initiative: RegisteredInitiative) -> None:
        first = ConfigurationRevision(
            initiative_id=initiative.id,
            revision=1,
            profile=initiative.profile,
            created_at=initiative.created_at,
            reason=ConfigurationRevisionReason.CREATED,
        )
        self.insert_with_revision(initiative, first)

    def insert_with_revision(
        self, initiative: RegisteredInitiative, revision: ConfigurationRevision
    ) -> None:
        """One transaction: current record, revision 1 and directory entry, only if absent."""
        if (
            revision.initiative_id != initiative.id
            or revision.revision != 1
            or revision.reason != ConfigurationRevisionReason.CREATED
            or revision.profile != initiative.profile
            or initiative.current_revision != 1
            or revision.created_at != initiative.created_at
        ):
            if self._read(initiative.id) is not None:
                raise InitiativeAlreadyExistsError(initiative.id)
            raise InitiativeRevisionConflictError(initiative.id)
        try:
            self._table.transact(self.creation_operations(initiative, revision))
        except TransactionRejected as error:
            if error.failed[:1] == (True,):
                raise InitiativeAlreadyExistsError(initiative.id) from None
            raise StoreUnavailable from None

    def creation_operations(
        self, initiative: RegisteredInitiative, revision: ConfigurationRevision
    ) -> list[dict]:
        """The conditional writes that create an initiative, for a caller that must commit
        them together with something else (onboarding adds the first administrator)."""
        absent = ("not_exists", "pk")
        return [
            self._table.put_op(_current_item(initiative, 1), absent),
            self._table.put_op(_revision_item(revision), absent),
            self._table.put_op(_directory_item(initiative.id), absent),
        ]

    def find_by_id(self, initiative_id: str) -> RegisteredInitiative | None:
        found = self._read(initiative_id)
        return found[0] if found else None

    def list_all(self) -> tuple[RegisteredInitiative, ...]:
        """Every registration in ID order, each read consistently via the directory."""
        records = []
        for entry in self._table.query_all(
            keys.INITIATIVE_DIRECTORY_PK, prefix=keys.initiative_directory_sk()
        ):
            found = self._read(entry.get("initiative_id"))
            if found is None:
                # The directory entry and the record are written together; one without the
                # other is damage, not an empty result.
                raise StoreUnavailable
            records.append(found[0])
        return tuple(records)

    def replace(self, initiative: RegisteredInitiative) -> None:
        current, version = self._require(initiative.id)
        self._replace(initiative, current, version)

    def replace_if_current(
        self, initiative: RegisteredInitiative, *, expected_current: RegisteredInitiative
    ) -> None:
        current, version = self._require(initiative.id)
        if current != expected_current:
            raise InitiativeRevisionConflictError(initiative.id)
        self._replace(initiative, current, version)

    def _replace(
        self, initiative: RegisteredInitiative, current: RegisteredInitiative, version: int
    ) -> None:
        if (
            initiative.current_revision != current.current_revision
            or initiative.profile != current.profile
        ):
            raise InitiativeRevisionConflictError(initiative.id)
        try:
            self._table.put(
                _current_item(initiative, version + 1), ("exists", "pk"), ("eq", "version", version)
            )
        except ConditionFailed:
            raise InitiativeRevisionConflictError(initiative.id) from None

    def append_revision(
        self,
        initiative: RegisteredInitiative,
        revision: ConfigurationRevision,
        *,
        expected_current: RegisteredInitiative,
    ) -> None:
        """One transaction: the new revision item and the current record, only if the record
        is still at the version at which it equalled `expected_current`."""
        current, version = self._require(initiative.id)
        if (
            current != expected_current
            or revision.initiative_id != initiative.id
            or revision.revision != current.current_revision + 1
            or revision.reason == ConfigurationRevisionReason.CREATED
            or initiative.current_revision != revision.revision
            or initiative.profile != revision.profile
            or initiative.created_at != current.created_at
            or initiative.status != current.status
            or initiative.updated_at != revision.created_at
        ):
            raise InitiativeRevisionConflictError(initiative.id)
        if revision.reason == ConfigurationRevisionReason.ROLLBACK:
            # Revisions are immutable, so this read cannot go stale before the transaction.
            source = self.find_revision(initiative.id, revision.source_revision)
            if source is None or source.profile != revision.profile:
                raise InitiativeRevisionConflictError(initiative.id)
        try:
            self._table.transact(
                [
                    self._table.put_op(
                        _current_item(initiative, version + 1),
                        ("exists", "pk"),
                        ("eq", "version", version),
                    ),
                    self._table.put_op(_revision_item(revision), ("not_exists", "pk")),
                ]
            )
        except TransactionRejected as error:
            if any(error.failed):
                raise InitiativeRevisionConflictError(initiative.id) from None
            raise StoreUnavailable from None

    def find_revision(self, initiative_id: str, revision: int) -> ConfigurationRevision | None:
        partition = _partition(initiative_id)
        if partition is None or type(revision) is not int or revision < 1:
            return None
        item = self._table.get(partition, keys.initiative_revision_sk(revision))
        return _revision(item) if item else None

    def list_revisions(self, initiative_id: str) -> tuple[ConfigurationRevision, ...]:
        partition = _partition(initiative_id)
        items = (
            self._table.query_all(partition, prefix=keys.initiative_revision_sk())
            if partition
            else []
        )
        if not items:
            raise InitiativeNotFoundError(initiative_id)
        return tuple(sorted((_revision(item) for item in items), key=lambda r: r.revision))
