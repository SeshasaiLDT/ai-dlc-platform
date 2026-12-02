"""Typed access to the single operational table: conditions, transactions, bounded pages."""

import base64
import json
from typing import Protocol

from .schema import GSI1, GSI2


class DynamoDbClient(Protocol):
    """The boto3 DynamoDB low-level client subset; this package has no SDK dependency."""

    def put_item(self, **kwargs: object) -> dict: ...

    def get_item(self, **kwargs: object) -> dict: ...

    def query(self, **kwargs: object) -> dict: ...

    def transact_write_items(self, **kwargs: object) -> dict: ...


class ConditionFailed(Exception):
    """A conditional write lost: the item changed, exists, or is absent."""


class TransactionRejected(Exception):
    """A transaction was cancelled; `failed[i]` is true for each failed condition."""

    def __init__(self, failed: tuple[bool, ...]):
        self.failed = failed
        super().__init__("transaction rejected")


class StoreUnavailable(Exception):
    """Any other storage failure. Callers fail closed; the cause is not exposed."""


class InvalidCursor(ValueError):
    """The pagination cursor is malformed or was issued for another partition."""


Condition = tuple  # ("not_exists", attr) | ("exists", attr) | (op, attr, value)
_OPERATORS = {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}


def _value(value) -> dict:
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int):
        return {"N": str(value)}
    if isinstance(value, str):
        return {"S": value}
    raise TypeError("operational attributes are strings, integers or booleans")


def encode(item: dict) -> dict:
    return {name: _value(value) for name, value in item.items() if value is not None}


def decode(item: dict) -> dict:
    decoded = {}
    for name, value in item.items():
        ((kind, raw),) = value.items()
        decoded[name] = int(raw) if kind == "N" else raw
    return decoded


def _expression(conditions: tuple[Condition, ...]) -> dict:
    """Every attribute is aliased, so reserved words (`status`, `state`) are always safe."""
    if not conditions:
        return {}
    atoms, names, values = [], {}, {}
    for index, condition in enumerate(conditions):
        names[f"#c{index}"] = condition[1]
        if condition[0] in {"exists", "not_exists"}:
            atoms.append(f"attribute_{condition[0]}(#c{index})")
        else:
            atoms.append(f"#c{index} {_OPERATORS[condition[0]]} :c{index}")
            values[f":c{index}"] = _value(condition[2])
    built = {"ConditionExpression": " AND ".join(atoms), "ExpressionAttributeNames": names}
    if values:
        built["ExpressionAttributeValues"] = values
    return built


def _code(error: Exception) -> str | None:
    response = getattr(error, "response", None)
    if isinstance(response, dict) and isinstance(response.get("Error"), dict):
        return response["Error"].get("Code")
    return None


class OperationalTable:
    def __init__(self, client: DynamoDbClient, table_name: str):
        if not isinstance(table_name, str) or not table_name.strip():
            raise ValueError("operational table name required")
        self._client, self.name = client, table_name

    def get(self, pk: str, sk: str) -> dict | None:
        try:
            response = self._client.get_item(
                TableName=self.name, Key=encode({"pk": pk, "sk": sk}), ConsistentRead=True
            )
        except Exception:
            raise StoreUnavailable from None
        item = response.get("Item")
        return decode(item) if item else None

    def put(self, item: dict, *conditions: Condition) -> None:
        try:
            self._client.put_item(TableName=self.name, Item=encode(item), **_expression(conditions))
        except Exception as error:
            if _code(error) == "ConditionalCheckFailedException":
                raise ConditionFailed from None
            raise StoreUnavailable from None

    def put_op(self, item: dict, *conditions: Condition) -> dict:
        return {"Put": {"TableName": self.name, "Item": encode(item), **_expression(conditions)}}

    def check_op(self, pk: str, sk: str, *conditions: Condition) -> dict:
        return {
            "ConditionCheck": {
                "TableName": self.name,
                "Key": encode({"pk": pk, "sk": sk}),
                **_expression(conditions),
            }
        }

    def transact(self, operations: list[dict]) -> None:
        try:
            self._client.transact_write_items(TransactItems=operations)
        except Exception as error:
            if _code(error) == "TransactionCanceledException":
                reasons = error.response.get("CancellationReasons") or ()
                raise TransactionRejected(
                    tuple(
                        isinstance(reason, dict) and reason.get("Code") == "ConditionalCheckFailed"
                        for reason in reasons
                    )
                ) from None
            raise StoreUnavailable from None

    def query(
        self,
        partition: str,
        *,
        prefix: str = "",
        between: tuple[str, str] | None = None,
        index: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        newest_first: bool = False,
    ) -> tuple[list[dict], str | None]:
        """One bounded page. Base-table reads are consistent; index reads cannot be."""
        if index not in (None, GSI1, GSI2):
            raise ValueError("unknown index")
        hash_name, range_name = (f"{index}pk", f"{index}sk") if index else ("pk", "sk")
        expression = "#h = :h"
        names = {"#h": hash_name}
        values = {":h": {"S": partition}}
        if between is not None:
            expression += " AND #r BETWEEN :a AND :b"
            names["#r"] = range_name
            values.update({":a": {"S": between[0]}, ":b": {"S": between[1]}})
        elif prefix:
            expression += " AND begins_with(#r, :p)"
            names["#r"] = range_name
            values[":p"] = {"S": prefix}
        request = dict(
            TableName=self.name,
            KeyConditionExpression=expression,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            ScanIndexForward=not newest_first,
        )
        if index:
            request["IndexName"] = index
        else:
            request["ConsistentRead"] = True
        if limit is not None:
            request["Limit"] = limit
        if cursor is not None:
            request["ExclusiveStartKey"] = self._start(cursor, partition, index, hash_name)
        try:
            response = self._client.query(**request)
        except Exception:
            raise StoreUnavailable from None
        last = response.get("LastEvaluatedKey")
        token = None
        if last:
            raw = json.dumps({"p": partition, "i": index or "", "k": last}, sort_keys=True)
            token = base64.urlsafe_b64encode(raw.encode()).decode()
        return [decode(item) for item in response.get("Items", ())], token

    def query_all(self, partition: str, *, prefix: str = "") -> list[dict]:
        """Every item of one bounded collection (for example an execution's steps)."""
        items, cursor = [], None
        while True:
            page, cursor = self.query(partition, prefix=prefix, cursor=cursor)
            items.extend(page)
            if cursor is None:
                return items

    @staticmethod
    def _start(cursor: str, partition: str, index: str | None, hash_name: str) -> dict:
        try:
            data = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            key = data["k"]
            if (
                data["p"] != partition
                or data["i"] != (index or "")
                or key[hash_name] != {"S": partition}
                or any(
                    set(value) != {"S"} or not isinstance(value["S"], str) for value in key.values()
                )
            ):
                raise ValueError
            return key
        except Exception:
            # A cursor is caller-supplied text; one issued for another partition is refused.
            raise InvalidCursor("invalid cursor") from None
