"""DynamoDB approval repository: the same approvals are visible to every Lambda function.

`commit` is one transaction, so a snapshot, its history version, its audit event and the index
items exist together or not at all:

    INIT#<initiative>#TOOLAPPROVAL#<approval>   META           current snapshot
                                                VER#<version>  immutable history
                                                EVT#<version>  audit event of that version
    INIT#<initiative>#TOOLAPPROVALPENDING       APPROVAL#<approval>   only while pending
    PLATFORM#TOOLAPPROVAL#<approval>            META           pointer: approval -> initiative
    PLATFORM#TOOLAPPROVALKEY#<sha256(key)>      META           pointer: request key -> approval
    PLATFORM#PRINCIPAL#<principal>#TOOLAPPROVALS  REQUESTED#<approval> | DECIDED#<approval>

Approval content is stored only under the initiative. Platform items are pointers; a pointer
is followed with a consistent read and the record it leads to must name the same approval,
initiative and principal, otherwise the read fails closed with `StoreUnavailable`.
Every read is a consistent `GetItem` or base-table `Query`: no index, no Scan.
"""

import json
from dataclasses import asdict, replace
from datetime import datetime
from enum import Enum
from hashlib import sha256

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.schema import MAX_ITEM_BYTES
from ai_dlc.adapters.dynamodb.table import (
    OperationalTable,
    StoreUnavailable,
    TransactionRejected,
    encode,
)
from ai_dlc.application.approval.errors import (
    ApprovalConflictError,
    ApprovalNotFoundError,
    ApprovalPersistenceError,
)
from ai_dlc.application.approval.models import ApprovalAuditEvent, ApprovalRecord, ApprovalStatus
from ai_dlc.application.authorization import JiraProjectTarget
from ai_dlc.application.tool_policy import (
    GitOperation,
    GitTarget,
    JiraOperation,
    ServiceNowOperation,
    ServiceNowTarget,
    ToolKind,
    ToolOperationRisk,
)

_MAX_PARTITION_KEY_BYTES, _MAX_SORT_KEY_BYTES = 2048, 1024
_OPERATIONS = {
    ToolKind.JIRA: JiraOperation,
    ToolKind.GIT: GitOperation,
    ToolKind.SERVICENOW: ServiceNowOperation,
}
_TARGETS = {
    ToolKind.JIRA: JiraProjectTarget,
    ToolKind.GIT: GitTarget,
    ToolKind.SERVICENOW: ServiceNowTarget,
}
_EVENT_IDENTIFIERS = (
    "event_id",
    "approval_id",
    "requester_id",
    "initiative_id",
    "base_decision_id",
    "tool_policy_decision_id",
)


class ApprovalRecordTooLargeError(ApprovalPersistenceError):
    """The approval does not fit a DynamoDB item or key. Nothing was written."""

    def __init__(self) -> None:
        Exception.__init__(self, "approval record is too large to store")


def _dump(value: ApprovalRecord | ApprovalAuditEvent) -> str:
    document = {
        name: item.isoformat()
        if isinstance(item, datetime)
        else item.value
        if isinstance(item, Enum)
        else item
        for name, item in asdict(value).items()
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


def _instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError
    return instant


def _tool_fields(data: dict) -> None:
    data["tool"] = ToolKind(data["tool"])
    data["operation"] = _OPERATIONS[data["tool"]](data["operation"])
    data["target"] = _TARGETS[data["tool"]](**data["target"])


def _record(item: dict, sort_key) -> ApprovalRecord:
    """Strict: a stored record that does not round-trip exactly, or that sits under a key
    other than its own, is refused, not repaired."""
    try:
        data = json.loads(item["doc"])
        _tool_fields(data)
        data["risk"] = ToolOperationRisk(data["risk"])
        data["status"] = ApprovalStatus(data["status"])
        data["requested_at"] = _instant(data["requested_at"])
        if data["decided_at"] is not None:
            data["decided_at"] = _instant(data["decided_at"])
        record = ApprovalRecord(**data)
        if (
            _dump(record) != item["doc"]
            or not isinstance(record.decided_by, str | None)
            or type(item["version"]) is not int
            or item["version"] != record.version
            or item["status"] != record.status.value
            or item["sk"] != sort_key(record)
            or item["pk"]
            != (
                keys.tool_approvals_pending_pk(record.initiative_id)
                if sort_key is _pending_sk
                else keys.tool_approval_pk(record.initiative_id, record.approval_id)
            )
        ):
            raise ValueError
        return record
    except Exception:
        raise StoreUnavailable from None


def _event(item: dict) -> ApprovalAuditEvent:
    try:
        data = json.loads(item["doc"])
        _tool_fields(data)
        data["to_status"] = ApprovalStatus(data["to_status"])
        if data["from_status"] is not None:
            data["from_status"] = ApprovalStatus(data["from_status"])
        data["occurred_at"] = _instant(data["occurred_at"])
        event = ApprovalAuditEvent(**data)
        revision = event.initiative_revision
        if (
            _dump(event) != item["doc"]
            or any(
                not isinstance(getattr(event, name), str) or not getattr(event, name).strip()
                for name in _EVENT_IDENTIFIERS
            )
            or not isinstance(event.approver_id, str | None)
            or (revision is not None and type(revision) is not int)
            or type(item["version"]) is not int
            or item["sk"] != keys.tool_approval_event_sk(item["version"])
            or item["pk"] != keys.tool_approval_pk(event.initiative_id, event.approval_id)
        ):
            raise ValueError
        return event
    except Exception:
        raise StoreUnavailable from None


def _snapshot_sk(record: ApprovalRecord) -> str:
    return keys.META


def _version_sk(record: ApprovalRecord) -> str:
    return keys.tool_approval_version_sk(record.version)


def _pending_sk(record: ApprovalRecord) -> str:
    return keys.tool_approval_sk(record.approval_id)


def _request_key_pk(request_key: str) -> str:
    """Request keys are free-form and unbounded, so the key holds a fixed-width digest."""
    if not isinstance(request_key, str) or not request_key:
        raise ValueError("request key required")
    return keys.tool_approval_request_key_pk(sha256(request_key.encode()).hexdigest())


def _storable(item: dict) -> dict:
    # Deliberately conservative (JSON-encoded size, which over-counts DynamoDB's own measure).
    if (
        len(item["pk"].encode()) > _MAX_PARTITION_KEY_BYTES
        or len(item["sk"].encode()) > _MAX_SORT_KEY_BYTES
        or len(json.dumps(encode(item), separators=(",", ":")).encode()) > MAX_ITEM_BYTES
    ):
        raise ApprovalRecordTooLargeError
    return item


class DynamoDbApprovalRepository:
    def __init__(self, client, table_name: str):
        self._table = OperationalTable(client, table_name)

    # -- reads ---------------------------------------------------------------------------

    def _stored(self, initiative_id: str, approval_id: str) -> ApprovalRecord:
        """The snapshot a pointer names. A pointer without its record is a broken store."""
        try:
            pk = keys.tool_approval_pk(initiative_id, approval_id)
        except Exception:
            raise StoreUnavailable from None
        item = self._table.get(pk, keys.META)
        if item is None:
            raise StoreUnavailable
        record = _record(item, _snapshot_sk)
        if record.approval_id != approval_id or record.initiative_id != initiative_id:
            raise StoreUnavailable
        return record

    def _find(self, approval_id: str) -> ApprovalRecord | None:
        try:
            pk = keys.tool_approval_lookup_pk(approval_id)
        except ValueError:
            return None  # not a storable ID, so nothing is stored under it
        if len(pk.encode()) > _MAX_PARTITION_KEY_BYTES:
            return None
        pointer = self._table.get(pk, keys.META)
        if pointer is None:
            return None
        if pointer.get("approval_id") != approval_id:
            raise StoreUnavailable
        return self._stored(pointer.get("initiative_id"), approval_id)

    def get(self, approval_id: str) -> ApprovalRecord:
        record = self._find(approval_id)
        if record is None:
            raise ApprovalNotFoundError
        return record

    def _request_key_pointer(self, request_key: str) -> dict | None:
        try:
            pk = _request_key_pk(request_key)
        except ValueError:
            return None
        return self._table.get(pk, keys.META)

    def get_by_request_key(self, request_key: str) -> ApprovalRecord | None:
        pointer = self._request_key_pointer(request_key)
        if pointer is None:
            return None
        if pointer.get("request_key") != request_key:
            raise StoreUnavailable
        record = self._stored(pointer.get("initiative_id"), pointer.get("approval_id"))
        if record.request_key != request_key:
            raise StoreUnavailable
        return record

    def history(self, approval_id: str) -> tuple[ApprovalRecord, ...]:
        current = self.get(approval_id)
        partition = keys.tool_approval_pk(current.initiative_id, approval_id)
        versions = tuple(
            _record(item, _version_sk)
            for item in self._table.query_all(partition, prefix=keys.tool_approval_version_sk())
        )
        if [record.version for record in versions] != list(range(1, len(versions) + 1)) or (
            len(versions) < current.version
        ):
            raise StoreUnavailable  # a gap means history was lost; never report a partial one
        return versions

    def audit_events(self, approval_id: str) -> tuple[ApprovalAuditEvent, ...]:
        current = self.get(approval_id)
        partition = keys.tool_approval_pk(current.initiative_id, approval_id)
        items = self._table.query_all(partition, prefix=keys.tool_approval_event_sk())
        if [item.get("version") for item in items] != list(range(1, len(items) + 1)) or (
            len(items) < current.version
        ):
            raise StoreUnavailable
        return tuple(_event(item) for item in items)

    def list_pending(self, initiative_id: str) -> tuple[ApprovalRecord, ...]:
        try:
            partition = keys.tool_approvals_pending_pk(initiative_id)
        except ValueError:
            return ()
        records = []
        for item in self._table.query_all(partition, prefix=keys.tool_approval_sk()):
            record = _record(item, _pending_sk)
            if record.status is not ApprovalStatus.PENDING:
                raise StoreUnavailable
            records.append(record)
        return tuple(sorted(records, key=lambda record: record.approval_id))

    def list_requested_by(self, principal_id: str) -> tuple[ApprovalRecord, ...]:
        return self._by_principal(
            principal_id, keys.tool_approval_requested_sk, lambda record: record.principal_id
        )

    def list_decided_by(self, principal_id: str) -> tuple[ApprovalRecord, ...]:
        return self._by_principal(
            principal_id, keys.tool_approval_decided_sk, lambda record: record.decided_by
        )

    def _by_principal(self, principal_id: str, sort_key, owner) -> tuple[ApprovalRecord, ...]:
        try:
            partition = keys.principal_tool_approvals_pk(principal_id)
        except ValueError:
            return ()
        if len(partition.encode()) > _MAX_PARTITION_KEY_BYTES:
            return ()
        records = []
        for pointer in self._table.query_all(partition, prefix=sort_key()):
            approval_id = pointer.get("approval_id")
            try:
                expected = sort_key(approval_id)
            except Exception:
                raise StoreUnavailable from None
            if pointer["sk"] != expected:
                raise StoreUnavailable
            record = self._stored(pointer.get("initiative_id"), approval_id)
            if owner(record) != principal_id:
                raise StoreUnavailable
            records.append(record)
        return tuple(sorted(records, key=lambda record: record.approval_id))

    # -- write ---------------------------------------------------------------------------

    def commit(
        self,
        record: ApprovalRecord,
        event: ApprovalAuditEvent,
        *,
        expected_version: int | None,
    ) -> ApprovalRecord:
        """One transaction. The checks below reproduce the in-memory repository's; the
        transaction's conditions are what make them hold against a concurrent writer."""
        current = self._find(record.approval_id)
        if expected_version is None:
            if (
                current is not None
                or self._request_key_pointer(record.request_key) is not None
                or record.version != 1
            ):
                raise ApprovalConflictError
        elif (
            current is None
            or current.version != expected_version
            or current.status is not ApprovalStatus.PENDING
            or record.version != expected_version + 1
            or record.request_key != current.request_key
            or replace(
                record,
                version=current.version,
                status=current.status,
                decided_at=current.decided_at,
                decided_by=current.decided_by,
            )
            != current
        ):
            raise ApprovalConflictError
        if event != ApprovalAuditEvent.for_transition(event.event_id, current, record):
            raise ValueError("approval audit event does not match transition")
        try:
            operations = self._operations(record, event, current)
        except ApprovalPersistenceError:
            raise
        except Exception:
            # An identifier that cannot form a key. Nothing was written.
            raise ApprovalPersistenceError from None
        try:
            self._table.transact(operations)
        except TransactionRejected as error:
            if any(error.failed):
                raise ApprovalConflictError from None
            raise StoreUnavailable from None
        return record

    def _operations(
        self, record: ApprovalRecord, event: ApprovalAuditEvent, current: ApprovalRecord | None
    ) -> list[dict]:
        table = self._table
        approval_id, initiative_id = record.approval_id, record.initiative_id
        partition = keys.tool_approval_pk(initiative_id, approval_id)
        pointer = {"approval_id": approval_id, "initiative_id": initiative_id}
        content = {
            **pointer,
            "version": record.version,
            "status": record.status.value,
            "doc": _dump(record),
        }
        snapshot = _storable(
            {"pk": partition, "sk": keys.META, "entity": "tool_approval", **content}
        )
        absent = ("not_exists", "pk")
        operations = [
            table.put_op(
                _storable(
                    {
                        "pk": partition,
                        "sk": keys.tool_approval_version_sk(record.version),
                        "entity": "tool_approval_version",
                        **content,
                    }
                ),
                absent,
            ),
            table.put_op(
                _storable(
                    {
                        "pk": partition,
                        "sk": keys.tool_approval_event_sk(record.version),
                        "entity": "tool_approval_audit",
                        **pointer,
                        "version": record.version,
                        "event_id": event.event_id,
                        "doc": _dump(event),
                    }
                ),
                absent,
            ),
        ]
        pending = {
            "pk": keys.tool_approvals_pending_pk(initiative_id),
            "sk": keys.tool_approval_sk(approval_id),
        }
        if current is None:
            return [
                table.put_op(snapshot, absent),
                *operations,
                table.put_op(
                    _storable(
                        {
                            "pk": keys.tool_approval_lookup_pk(approval_id),
                            "sk": keys.META,
                            "entity": "tool_approval_lookup",
                            **pointer,
                        }
                    ),
                    absent,
                ),
                table.put_op(
                    _storable(
                        {
                            "pk": _request_key_pk(record.request_key),
                            "sk": keys.META,
                            "entity": "tool_approval_request_key",
                            **pointer,
                            "request_key": record.request_key,
                        }
                    ),
                    absent,
                ),
                table.put_op(
                    _storable({**pending, "entity": "tool_approval_pending", **content}), absent
                ),
                self._principal_op(record, record.principal_id, keys.tool_approval_requested_sk),
            ]
        return [
            table.put_op(
                snapshot,
                ("exists", "pk"),
                ("eq", "version", current.version),
                ("eq", "status", ApprovalStatus.PENDING.value),
            ),
            *operations,
            {"Delete": {"TableName": table.name, "Key": encode(pending)}},
            self._principal_op(record, record.decided_by, keys.tool_approval_decided_sk),
        ]

    def _principal_op(self, record: ApprovalRecord, principal_id: str, sort_key) -> dict:
        return self._table.put_op(
            _storable(
                {
                    "pk": keys.principal_tool_approvals_pk(principal_id),
                    "sk": sort_key(record.approval_id),
                    "entity": "tool_approval_principal",
                    "approval_id": record.approval_id,
                    "initiative_id": record.initiative_id,
                    "principal_id": principal_id,
                }
            ),
            ("not_exists", "pk"),
        )
