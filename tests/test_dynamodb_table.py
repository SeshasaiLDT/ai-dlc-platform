"""The operational table helper against the local double: conditions, transactions, limits."""

import pytest

from ai_dlc.adapters.dynamodb.local import LocalClientError, LocalDynamoDbClient
from ai_dlc.adapters.dynamodb.schema import GSI1, table_definition
from ai_dlc.adapters.dynamodb.table import (
    ConditionFailed,
    InvalidCursor,
    OperationalTable,
    StoreUnavailable,
    TransactionRejected,
)

NAME = "ops"


def table():
    client = LocalDynamoDbClient(table_definition(NAME))
    return OperationalTable(client, NAME), client


def item(sk, pk="INIT#a#WS#w", **extra):
    return {"pk": pk, "sk": sk, "revision": 1, **extra}


def test_conditional_put_rejects_duplicates_and_stale_revisions():
    t, client = table()
    t.put(item("META"), ("not_exists", "pk"))
    with pytest.raises(ConditionFailed):
        t.put(item("META"), ("not_exists", "pk"))
    t.put(item("META", revision=2), ("exists", "pk"), ("eq", "revision", 1))
    with pytest.raises(ConditionFailed):
        t.put(item("META", revision=3), ("exists", "pk"), ("eq", "revision", 1))
    assert t.get("INIT#a#WS#w", "META")["revision"] == 2
    assert t.get("INIT#a#WS#w", "MISSING") is None
    # Reserved words are always aliased rather than written into the expression.
    put = [call for name, call in client.calls if name == "put_item"][-1]
    assert put["ConditionExpression"] == "attribute_exists(#c0) AND #c1 = :c1"
    assert put["ExpressionAttributeNames"] == {"#c0": "pk", "#c1": "revision"}
    assert [call for name, call in client.calls if name == "get_item"][0]["ConsistentRead"]


def test_transaction_is_all_or_nothing_and_reports_the_failed_condition():
    t, _ = table()
    t.put(item("META"))
    with pytest.raises(TransactionRejected) as rejected:
        t.transact(
            [
                t.put_op(item("NEW"), ("not_exists", "pk")),
                t.put_op(item("META", revision=2), ("eq", "revision", 9)),
            ]
        )
    assert rejected.value.failed == (False, True)
    assert t.get("INIT#a#WS#w", "NEW") is None
    t.transact(
        [
            t.put_op(item("NEW"), ("not_exists", "pk")),
            t.check_op("INIT#a#WS#w", "META", ("eq", "revision", 1)),
        ]
    )
    assert t.get("INIT#a#WS#w", "NEW") is not None


def test_dynamodb_limits_are_enforced_by_the_double():
    t, client = table()
    with pytest.raises(StoreUnavailable):
        t.put(item("BIG", doc="x" * 400_001))
    with pytest.raises(StoreUnavailable):
        t.transact([t.put_op(item(f"I{n:03d}")) for n in range(101)])
    with pytest.raises(StoreUnavailable):
        t.transact([t.put_op(item(f"I{n:03d}", doc="x" * 390_000)) for n in range(11)])
    with pytest.raises(StoreUnavailable):
        t.transact([t.put_op(item("SAME")), t.put_op(item("SAME"))])
    # Index reads cannot be strongly consistent, exactly as in DynamoDB.
    with pytest.raises(LocalClientError):
        client.query(
            TableName=NAME,
            IndexName=GSI1,
            ConsistentRead=True,
            KeyConditionExpression="gsi1pk = :h",
            ExpressionAttributeValues={":h": {"S": "x"}},
        )
    with pytest.raises(LocalClientError):
        client.put_item(TableName=NAME, Item={"pk": {"S": "p"}, "sk": {"S": "s"}},
                        ConditionExpression="size(doc) > :n")  # fmt: skip
    with pytest.raises(LocalClientError):
        client.put_item(TableName="other", Item={"pk": {"S": "p"}, "sk": {"S": "s"}})
    # A page stops at 1 MB even without a Limit.
    for n in range(4):
        t.put(item(f"PAGE#{n}", doc="x" * 300_000))
    page, cursor = t.query("INIT#a#WS#w", prefix="PAGE#")
    assert len(page) == 3 and cursor
    assert len(t.query_all("INIT#a#WS#w", prefix="PAGE#")) == 4


def test_bounded_pages_cursor_binding_and_sparse_index():
    t, client = table()
    for n in range(5):
        t.put(item(f"TASK#{n}", gsi1pk="INIT#a#LIST" if n % 2 == 0 else None, gsi1sk=f"{n}"))
    t.put(item("TASK#x", pk="INIT#b#WS#w"))
    first, cursor = t.query("INIT#a#WS#w", prefix="TASK#", limit=2, newest_first=True)
    second, cursor2 = t.query(
        "INIT#a#WS#w", prefix="TASK#", limit=2, cursor=cursor, newest_first=True
    )
    last, end = t.query("INIT#a#WS#w", prefix="TASK#", limit=2, cursor=cursor2, newest_first=True)
    assert [row["sk"] for row in first + second + last] == [f"TASK#{n}" for n in (4, 3, 2, 1, 0)]
    assert end is None
    # A cursor is bound to its partition and index; garbage is refused before any read.
    reads = len(client.calls)
    for bad in (cursor, "not-a-cursor", ""):
        with pytest.raises(InvalidCursor):
            t.query("INIT#b#WS#w", prefix="TASK#", limit=2, cursor=bad)
    with pytest.raises(InvalidCursor):
        t.query("INIT#a#WS#w", index=GSI1, limit=2, cursor=cursor)
    assert len(client.calls) == reads
    indexed, _ = t.query("INIT#a#LIST", index=GSI1)
    assert [row["sk"] for row in indexed] == ["TASK#0", "TASK#2", "TASK#4"]
    ranged, _ = t.query("INIT#a#WS#w", between=("TASK#1", "TASK#3"))
    assert [row["sk"] for row in ranged] == ["TASK#1", "TASK#2", "TASK#3"]


def test_storage_failures_are_opaque():
    t, client = table()
    for operation, call in (
        ("put_item", lambda: t.put(item("X"))),
        ("get_item", lambda: t.get("p", "s")),
        ("query", lambda: t.query("p")),
        ("transact_write_items", lambda: t.transact([t.put_op(item("Y"))])),
    ):
        client.fail(operation, "ProvisionedThroughputExceededException")
        with pytest.raises(StoreUnavailable) as failure:
            call()
        assert "Throughput" not in str(failure.value)
    with pytest.raises(ValueError):
        OperationalTable(client, " ")
