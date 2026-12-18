"""DynamoDB Resource Binding store, shared by the control plane and every agent runtime.

Isolation between initiatives (a dedicated knowledge connection is not shared, two initiatives
do not share one location unfiltered, artifact prefixes do not overlap) depends on *other*
bindings, so a conditional put on one item cannot enforce it. Every write here is therefore a
transaction of two items: the binding, and a guard item whose version must still be the one
read before the rules were checked. Two concurrent writes cannot both pass: the second finds
the guard moved, re-reads every binding and checks again. Binding changes are rare
administrative actions, so serialising them costs nothing that matters.
"""

import json
from datetime import datetime

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.table import OperationalTable, StoreUnavailable, TransactionRejected
from ai_dlc.application.resource_bindings.errors import (
    BindingConflictError,
    BindingExistsError,
    BindingNotFoundError,
)
from ai_dlc.application.resource_bindings.models import (
    ArtifactStoreBinding,
    BindingStatus,
    GitRepositoryBinding,
    JiraBinding,
    KnowledgeBinding,
    KnowledgeIsolation,
    MetadataFilter,
    ResourceAccess,
    ResourceBinding,
    ResourceBindingKey,
    ResourceType,
    ServiceNowBinding,
)
from ai_dlc.domain.initiative.enums import GitProvider

from .in_memory import validate_isolation

_ATTEMPTS = 4


def _details_document(details) -> dict:
    if isinstance(details, JiraBinding):
        return {"connection_alias": details.connection_alias, "site_alias": details.site_alias}
    if isinstance(details, ServiceNowBinding):
        return {
            "connection_alias": details.connection_alias,
            "instance_alias": details.instance_alias,
        }
    if isinstance(details, GitRepositoryBinding):
        return {
            "provider": details.provider.value,
            "connection_alias": details.connection_alias,
            "owner": details.owner,
            "repository": details.repository,
        }
    if isinstance(details, KnowledgeBinding):
        return {
            "connection_alias": details.connection_alias,
            "table": details.table,
            "isolation": details.isolation.value,
            "namespace": details.namespace,
            "mandatory_filters": [[f.field, f.value] for f in details.mandatory_filters],
        }
    return {"bucket_alias": details.bucket_alias, "prefix": details.prefix}


def _details(resource_type: ResourceType, document: dict):
    if resource_type is ResourceType.JIRA:
        return JiraBinding(**document)
    if resource_type is ResourceType.SERVICENOW:
        return ServiceNowBinding(**document)
    if resource_type is ResourceType.GIT_REPOSITORY:
        return GitRepositoryBinding(**{**document, "provider": GitProvider(document["provider"])})
    if resource_type is ResourceType.KNOWLEDGE:
        return KnowledgeBinding(
            document["connection_alias"],
            document["table"],
            KnowledgeIsolation(document["isolation"]),
            document["namespace"],
            tuple(MetadataFilter(*pair) for pair in document["mandatory_filters"]),
        )
    return ArtifactStoreBinding(**document)


def _document(binding: ResourceBinding) -> dict:
    key = binding.key
    return {
        "environment": key.environment,
        "initiative_id": key.initiative_id,
        "resource_type": key.resource_type.value,
        "logical_resource_id": key.logical_resource_id,
        "details": _details_document(binding.details),
        "status": binding.status.value,
        "revision": binding.revision,
        "created_at": binding.created_at.isoformat(),
        "updated_at": binding.updated_at.isoformat(),
        "access": binding.access.value,
    }


def _sk(key: ResourceBindingKey) -> str:
    return keys.binding_sk(
        key.environment, key.initiative_id, key.resource_type.value, key.logical_resource_id
    )


def _item(binding: ResourceBinding) -> dict:
    return {
        "pk": keys.BINDINGS_PK,
        "sk": _sk(binding.key),
        "entity": "resource_binding",
        "initiative_id": binding.key.initiative_id,
        "revision": binding.revision,
        "doc": json.dumps(_document(binding), sort_keys=True),
    }


def _binding(item: dict) -> ResourceBinding:
    """Strict: a document that does not round-trip, or disagrees with its key, is refused."""
    try:
        document = json.loads(item["doc"])
        resource_type = ResourceType(document["resource_type"])
        binding = ResourceBinding(
            ResourceBindingKey(
                document["environment"],
                document["initiative_id"],
                resource_type,
                document["logical_resource_id"],
            ),
            _details(resource_type, document["details"]),
            BindingStatus(document["status"]),
            document["revision"],
            datetime.fromisoformat(document["created_at"]),
            datetime.fromisoformat(document["updated_at"]),
            ResourceAccess(document["access"]),
        )
        if (
            _document(binding) != document
            or item["sk"] != _sk(binding.key)
            or item["revision"] != binding.revision
        ):
            raise ValueError
        return binding
    except Exception:
        raise StoreUnavailable from None


class DynamoDbResourceBindingRepository:
    def __init__(self, client, table_name: str) -> None:
        self._table = OperationalTable(client, table_name)

    def find(self, key: ResourceBindingKey) -> ResourceBinding | None:
        item = self._table.get(keys.BINDINGS_PK, _sk(key))
        return None if item is None else _binding(item)

    def list_all(self) -> tuple[ResourceBinding, ...]:
        items = self._table.query_all(keys.BINDINGS_PK, prefix=keys.binding_sk())
        return tuple(_binding(item) for item in items)

    def insert(self, binding: ResourceBinding) -> None:
        self._write(binding, None)

    def replace(self, binding: ResourceBinding, *, expected_revision: int) -> None:
        if type(expected_revision) is not int:
            raise BindingConflictError("resource binding changed; retry")
        self._write(binding, expected_revision)

    def _write(self, binding: ResourceBinding, expected_revision: int | None) -> None:
        for _ in range(_ATTEMPTS):
            guard = self._table.get(keys.BINDINGS_PK, keys.BINDING_GUARD_SK)
            version = guard["version"] if guard else 0
            stored = {item.key: item for item in self.list_all()}
            current = stored.pop(binding.key, None)
            if expected_revision is None:
                if current is not None:
                    raise BindingExistsError("resource binding already exists")
                condition = ("not_exists", "pk")
            else:
                if current is None:
                    raise BindingNotFoundError("resource binding not found")
                if (
                    current.revision != expected_revision
                    or binding.revision != current.revision + 1
                    or binding.created_at != current.created_at
                ):
                    raise BindingConflictError("resource binding changed; retry")
                condition = ("eq", "revision", expected_revision)
            validate_isolation(binding, tuple(stored.values()))
            moved = {
                "pk": keys.BINDINGS_PK,
                "sk": keys.BINDING_GUARD_SK,
                "entity": "resource_binding_guard",
                "version": version + 1,
            }
            try:
                self._table.transact(
                    [
                        self._table.put_op(
                            moved, ("eq", "version", version) if guard else ("not_exists", "pk")
                        ),
                        self._table.put_op(_item(binding), condition),
                    ]
                )
                return
            except TransactionRejected:
                # Something was written since the read: check everything again.
                continue
        raise BindingConflictError("resource binding changed; retry")
