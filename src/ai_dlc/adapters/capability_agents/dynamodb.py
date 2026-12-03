"""DynamoDB trusted check records (single operational table, write-once)."""

import asyncio

from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.table import ConditionFailed, OperationalTable, StoreUnavailable
from ai_dlc.application.capability_agents.checks import CheckRecord, CheckRecordConflict


class DynamoDbCheckRecordStore:
    def __init__(self, client, table_name: str) -> None:
        self._table = OperationalTable(client, table_name)

    def _put(self, record: CheckRecord) -> None:
        item = {
            "pk": keys.check_record_pk(record.initiative_id, record.record_id),
            "sk": keys.META,
            "entity": "check_record",
            "initiative_id": record.initiative_id,
            "doc": record.model_dump_json(),
        }
        try:
            self._table.put(item, ("not_exists", "pk"))
        except ConditionFailed:
            existing = self._get(record.initiative_id, record.record_id)
            if existing != record:  # an identical repeat is idempotent; anything else conflicts
                raise CheckRecordConflict(record.record_id) from None

    def _get(self, initiative_id: str, record_id: str) -> CheckRecord | None:
        item = self._table.get(keys.check_record_pk(initiative_id, record_id), keys.META)
        return CheckRecord.model_validate_json(item["doc"]) if item else None

    async def put_many(self, records: tuple[CheckRecord, ...]) -> None:
        def run() -> None:
            for record in records:
                self._put(record)

        try:
            await asyncio.to_thread(run)
        except StoreUnavailable:
            raise RuntimeError("check_store_unavailable") from None

    async def get_many(
        self, initiative_id: str, record_ids: tuple[str, ...]
    ) -> dict[str, CheckRecord]:
        def run() -> dict[str, CheckRecord]:
            found = {}
            for record_id in record_ids:
                try:
                    item = self._get(initiative_id, record_id)
                except ValueError:
                    continue  # malformed stored data is treated as absent
                if item is not None:
                    found[record_id] = item
            return found

        try:
            return await asyncio.to_thread(run)
        except StoreUnavailable:
            raise RuntimeError("check_store_unavailable") from None
