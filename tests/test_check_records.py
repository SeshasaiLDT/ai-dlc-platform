"""Trusted check records: a strict, write-once contract and its storage adapters."""

import asyncio

import pytest
from pydantic import ValidationError
from support.capability_checks import make_record
from support.operational import TABLE, OperationalWorld

from ai_dlc.adapters.capability_agents.dynamodb import DynamoDbCheckRecordStore
from ai_dlc.application.capability_agents.checks import (
    CheckRecordConflict,
    InMemoryCheckRecordStore,
)

INIT = "initiative-alpha"


def stores():
    return [InMemoryCheckRecordStore(), DynamoDbCheckRecordStore(OperationalWorld().client, TABLE)]


def test_a_record_cannot_contradict_its_own_exit_code():
    good = make_record(INIT, exit_code=1)
    with pytest.raises(ValidationError):
        good.model_copy(update={"success": True}).model_validate(
            {**good.model_dump(), "success": True}
        )
    with pytest.raises(ValidationError):
        type(good).model_validate({**good.model_dump(), "extra_field": 1})
    with pytest.raises(ValidationError):
        type(good).model_validate({**good.model_dump(), "content_after": "short"})


@pytest.mark.parametrize("store", stores(), ids=["memory", "dynamodb"])
def test_records_are_write_once_idempotent_and_initiative_scoped(store):
    record = make_record(INIT)
    asyncio.run(store.put_many((record,)))
    asyncio.run(store.put_many((record,)))  # the same observation again is a no-op
    found = asyncio.run(store.get_many(INIT, (record.record_id, "chk-" + "0" * 32)))
    assert found == {record.record_id: record}
    assert asyncio.run(store.get_many("initiative-beta", (record.record_id,))) == {}
    altered = type(record).model_validate({**record.model_dump(), "exit_code": 2, "success": False})
    with pytest.raises(CheckRecordConflict):
        asyncio.run(store.put_many((altered,)))
    assert asyncio.run(store.get_many(INIT, (record.record_id,)))[record.record_id] == record


def test_the_dynamodb_store_reports_unavailability_without_leaking_details():
    class Broken:
        def __getattr__(self, name):
            def fail(**kwargs):
                raise RuntimeError("secret table detail")

            return fail

    store = DynamoDbCheckRecordStore(Broken(), TABLE)
    with pytest.raises(RuntimeError, match="check_store_unavailable"):
        asyncio.run(store.get_many(INIT, (make_record(INIT).record_id,)))
