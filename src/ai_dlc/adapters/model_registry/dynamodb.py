"""DynamoDB model registry: deployment records and their audit log, shared by every runtime.

`commit` is one transaction: the record (conditional on its stored revision) and the audit
event (create-only) are written together or not at all.
"""

import json
from datetime import datetime

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.table import OperationalTable, StoreUnavailable, TransactionRejected
from ai_dlc.application.model_registry.errors import (
    DeploymentExistsError,
    DeploymentNotFoundError,
    ModelRegistryAuditError,
    RevisionConflictError,
)
from ai_dlc.application.model_registry.models import (
    ModelRegistryAuditEvent,
    RegisteredModel,
    RegistryOperation,
)


def _event_document(event: ModelRegistryAuditEvent) -> dict:
    return {
        "deployment_id": event.deployment_id,
        "operation": event.operation.value,
        "actor_id": event.actor_id,
        "occurred_at": event.occurred_at.isoformat(),
        "previous_revision": event.previous_revision,
        "new_revision": event.new_revision,
        "changed_fields": list(event.changed_fields),
        "correlation_id": event.correlation_id,
        "authorization_decision_id": event.authorization_decision_id,
    }


def _event(item: dict) -> ModelRegistryAuditEvent:
    """Strict: a document that does not round-trip exactly is refused, not repaired."""
    try:
        document = json.loads(item["doc"])
        event = ModelRegistryAuditEvent(
            deployment_id=document["deployment_id"],
            operation=RegistryOperation(document["operation"]),
            actor_id=document["actor_id"],
            occurred_at=datetime.fromisoformat(document["occurred_at"]),
            previous_revision=document["previous_revision"],
            new_revision=document["new_revision"],
            changed_fields=tuple(document["changed_fields"]),
            correlation_id=document["correlation_id"],
            authorization_decision_id=document["authorization_decision_id"],
        )
        if _event_document(event) != document or item["sk"] != _event_sk(event):
            raise ValueError
        return event
    except Exception:
        raise StoreUnavailable from None


def _event_sk(event: ModelRegistryAuditEvent) -> str:
    return keys.model_audit_sk(event.occurred_at, event.deployment_id, event.new_revision)


def _record(item: dict) -> RegisteredModel:
    try:
        record = RegisteredModel.model_validate_json(item["doc"])
        if keys.model_sk(record.deployment_id) != item["sk"] or record.revision != item["revision"]:
            raise ValueError
        return record
    except Exception:
        raise StoreUnavailable from None


class DynamoDbModelRegistryRepository:
    def __init__(self, client, table_name: str):
        self._table = OperationalTable(client, table_name)

    def _stored(self, deployment_id: str) -> dict | None:
        try:
            sk = keys.model_sk(deployment_id) if deployment_id else None
        except ValueError:
            sk = None  # not a storable ID, so nothing is registered under it
        return self._table.get(keys.MODEL_REGISTRY_PK, sk) if sk else None

    def get(self, deployment_id: str) -> RegisteredModel | None:
        item = self._stored(deployment_id)
        return _record(item) if item else None

    def list_all(self) -> tuple[RegisteredModel, ...]:
        items = self._table.query_all(keys.MODEL_REGISTRY_PK, prefix=keys.model_sk())
        return tuple(sorted((_record(item) for item in items), key=lambda r: r.deployment_id))

    def commit(
        self,
        record: RegisteredModel,
        event: ModelRegistryAuditEvent,
        *,
        expected_revision: int | None,
    ) -> None:
        """One transaction: the record, conditional on the stored revision (or on absence),
        and its create-only audit event. Either both are stored or neither is."""
        if event.deployment_id != record.deployment_id or event.new_revision != record.revision:
            raise ValueError("audit event does not describe the record")
        if expected_revision is not None and type(expected_revision) is not int:
            raise RevisionConflictError("stale revision")
        record_item = {
            "pk": keys.MODEL_REGISTRY_PK,
            "sk": keys.model_sk(record.deployment_id),
            "entity": "model_deployment",
            "deployment_id": record.deployment_id,
            "revision": record.revision,
            "enabled": record.enabled,
            "doc": record.model_dump_json(),
        }
        event_item = {
            "pk": keys.MODEL_AUDIT_PK,
            "sk": _event_sk(event),
            "entity": "model_registry_audit",
            "deployment_id": event.deployment_id,
            "revision": event.new_revision,
            "doc": json.dumps(_event_document(event), sort_keys=True, separators=(",", ":")),
        }
        condition = (
            (("not_exists", "pk"),)
            if expected_revision is None
            else (("exists", "pk"), ("eq", "revision", expected_revision))
        )
        try:
            self._table.transact(
                [
                    self._table.put_op(record_item, *condition),
                    self._table.put_op(event_item, ("not_exists", "pk")),
                ]
            )
        except TransactionRejected as error:
            if error.failed[:1] == (True,):
                if expected_revision is None:
                    raise DeploymentExistsError("deployment already registered") from None
                if self._stored(record.deployment_id) is None:
                    raise DeploymentNotFoundError("deployment not found") from None
                raise RevisionConflictError("stale revision") from None
            if any(error.failed):
                raise ModelRegistryAuditError(
                    "audit event not recorded; change not applied"
                ) from None
            raise StoreUnavailable from None

    def audit_events(self, deployment_id: str | None = None) -> tuple[ModelRegistryAuditEvent, ...]:
        """All pages, ordered by time, then deployment and revision. For one deployment the
        order is by revision, which is exactly its commit order."""
        events = [_event(item) for item in self._table.query_all(keys.MODEL_AUDIT_PK)]
        if deployment_id is None:
            return tuple(events)
        return tuple(
            sorted(
                (event for event in events if event.deployment_id == deployment_id),
                key=lambda event: event.new_revision,
            )
        )
