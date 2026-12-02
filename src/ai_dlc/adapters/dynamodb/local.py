"""In-process DynamoDB double for tests and local development. Not durable, not AWS.

It implements only the low-level client subset the operational adapters use and rejects
anything else, so an adapter cannot silently depend on behaviour this double does not model.
Modelled: key schema, conditional writes, all-or-nothing transactions, item/transaction/page
size limits, sparse GSIs and paginated queries. Not modelled: GSI propagation delay (index
reads are immediately consistent here), capacity, throttling, TTL deletion, IAM.
"""

import json
import re
from copy import deepcopy
from decimal import Decimal
from threading import RLock

from .schema import (
    MAX_ITEM_BYTES,
    MAX_QUERY_PAGE_BYTES,
    MAX_TRANSACTION_BYTES,
    MAX_TRANSACTION_ITEMS,
)

_ATOM = re.compile(r"^(\S+) (=|<>|<=|>=|<|>) (:\w+)$")
_EXISTS = re.compile(r"^attribute_(not_)?exists\((\S+)\)$")
_KEY = re.compile(r"^(\S+) = (:\w+)(?: AND (.+))?$")
_BEGINS = re.compile(r"^begins_with\((\S+), (:\w+)\)$")
_BETWEEN = re.compile(r"^(\S+) BETWEEN (:\w+) AND (:\w+)$")


class LocalClientError(Exception):
    """Shaped like botocore.exceptions.ClientError: adapters read only `response`."""

    def __init__(self, code: str, message: str = "", reasons: list[dict] | None = None):
        self.response = {"Error": {"Code": code, "Message": message}}
        if reasons is not None:
            self.response["CancellationReasons"] = reasons
        super().__init__(f"{code}: {message}")


def _invalid(message: str) -> LocalClientError:
    return LocalClientError("ValidationException", message)


def _scalar(value: dict):
    ((kind, raw),) = value.items()
    if kind == "N":
        return Decimal(raw)
    if kind in {"S", "BOOL"}:
        return raw
    raise _invalid("only S, N and BOOL attributes can be compared")


def _size(item: dict) -> int:
    return len(json.dumps(item, separators=(",", ":")).encode())


class LocalDynamoDbClient:
    def __init__(self, *definitions: dict):
        self._tables = {
            definition["TableName"]: {
                "indexes": {
                    index["IndexName"]: tuple(key["AttributeName"] for key in index["KeySchema"])
                    for index in definition.get("GlobalSecondaryIndexes", ())
                },
                "items": {},
            }
            for definition in definitions
        }
        self._lock = RLock()
        self._failures: list[tuple[str, str]] = []
        self.calls: list[tuple[str, dict]] = []

    def fail(self, operation: str, code: str = "InternalServerError", times: int = 1) -> None:
        """Make the next `times` calls of one operation raise an AWS-shaped error."""
        self._failures.extend([(operation, code)] * times)

    def _enter(self, operation: str, kwargs: dict) -> dict:
        self.calls.append((operation, deepcopy(kwargs)))
        for index, (name, code) in enumerate(self._failures):
            if name == operation:
                del self._failures[index]
                raise LocalClientError(code, "injected failure")
        table = self._tables.get(kwargs.get("TableName"))
        if table is None and operation != "transact_write_items":
            raise LocalClientError("ResourceNotFoundException", "table not found")
        return table

    @staticmethod
    def _key(item: dict) -> tuple[str, str]:
        try:
            return item["pk"]["S"], item["sk"]["S"]
        except (KeyError, TypeError):
            raise _invalid("pk and sk string keys required") from None

    @staticmethod
    def _name(token: str, names: dict | None) -> str:
        if token.startswith("#"):
            if not names or token not in names:
                raise _invalid(f"undefined name {token}")
            return names[token]
        return token

    def _holds(self, expression, item, names, values) -> bool:
        if expression is None:
            return True
        for atom in expression.split(" AND "):
            exists = _EXISTS.match(atom)
            if exists:
                present = item is not None and self._name(exists.group(2), names) in item
                if present == bool(exists.group(1)):
                    return False
                continue
            compare = _ATOM.match(atom)
            if not compare or not values or compare.group(3) not in values:
                raise _invalid(f"unsupported condition: {atom}")
            actual = (item or {}).get(self._name(compare.group(1), names))
            if actual is None:
                return False
            left, right = _scalar(actual), _scalar(values[compare.group(3)])
            if type(left) is not type(right):
                return False
            if not {
                "=": left == right,
                "<>": left != right,
                "<": left < right,
                "<=": left <= right,
                ">": left > right,
                ">=": left >= right,
            }[compare.group(2)]:
                return False
        return True

    def _check_item(self, item: dict) -> None:
        self._key(item)
        if _size(item) > MAX_ITEM_BYTES:
            raise _invalid("Item size has exceeded the maximum allowed size")

    def put_item(self, **kwargs):
        with self._lock:
            table = self._enter("put_item", kwargs)
            item = kwargs["Item"]
            self._check_item(item)
            if not self._holds(
                kwargs.get("ConditionExpression"),
                table["items"].get(self._key(item)),
                kwargs.get("ExpressionAttributeNames"),
                kwargs.get("ExpressionAttributeValues"),
            ):
                raise LocalClientError("ConditionalCheckFailedException", "condition failed")
            table["items"][self._key(item)] = deepcopy(item)
            return {}

    def get_item(self, **kwargs):
        with self._lock:
            table = self._enter("get_item", kwargs)
            item = table["items"].get(self._key(kwargs["Key"]))
            return {"Item": deepcopy(item)} if item is not None else {}

    def delete_item(self, **kwargs):
        with self._lock:
            table = self._enter("delete_item", kwargs)
            key = self._key(kwargs["Key"])
            if not self._holds(
                kwargs.get("ConditionExpression"),
                table["items"].get(key),
                kwargs.get("ExpressionAttributeNames"),
                kwargs.get("ExpressionAttributeValues"),
            ):
                raise LocalClientError("ConditionalCheckFailedException", "condition failed")
            old = table["items"].pop(key, None)
            return {"Attributes": old} if old and kwargs.get("ReturnValues") == "ALL_OLD" else {}

    def transact_write_items(self, **kwargs):
        with self._lock:
            self._enter("transact_write_items", kwargs)
            operations = kwargs["TransactItems"]
            if not 1 <= len(operations) <= MAX_TRANSACTION_ITEMS:
                raise _invalid("a transaction holds 1 to 100 items")
            planned, seen, total = [], set(), 0
            for operation in operations:
                ((kind, body),) = operation.items()
                if kind not in {"Put", "ConditionCheck", "Delete"}:
                    raise _invalid(f"unsupported transaction operation {kind}")
                table = self._tables.get(body.get("TableName"))
                if table is None:
                    raise LocalClientError("ResourceNotFoundException", "table not found")
                target = body["Item"] if kind == "Put" else body["Key"]
                if kind == "Put":
                    self._check_item(target)
                    total += _size(target)
                key = (body["TableName"], *self._key(target))
                if key in seen:
                    raise _invalid("a transaction cannot target one item twice")
                seen.add(key)
                planned.append((kind, table, key[1:], body))
            if total > MAX_TRANSACTION_BYTES:
                raise _invalid("transaction exceeds the 4 MB aggregate limit")
            reasons = [
                {"Code": "None"}
                if self._holds(
                    body.get("ConditionExpression"),
                    table["items"].get(key),
                    body.get("ExpressionAttributeNames"),
                    body.get("ExpressionAttributeValues"),
                )
                else {"Code": "ConditionalCheckFailed"}
                for _, table, key, body in planned
            ]
            if any(reason["Code"] != "None" for reason in reasons):
                raise LocalClientError(
                    "TransactionCanceledException", "transaction cancelled", reasons
                )
            for kind, table, key, body in planned:
                if kind == "Put":
                    table["items"][key] = deepcopy(body["Item"])
                elif kind == "Delete":
                    table["items"].pop(key, None)
            return {}

    def query(self, **kwargs):
        with self._lock:
            table = self._enter("query", kwargs)
            index = kwargs.get("IndexName")
            if index is not None and index not in table["indexes"]:
                raise _invalid("unknown index")
            if index is not None and kwargs.get("ConsistentRead"):
                raise _invalid("Consistent reads are not supported on global secondary indexes")
            hash_name, range_name = table["indexes"][index] if index else ("pk", "sk")
            names, values = (
                kwargs.get("ExpressionAttributeNames"),
                kwargs.get("ExpressionAttributeValues") or {},
            )
            match = _KEY.match(kwargs.get("KeyConditionExpression", ""))
            if not match or self._name(match.group(1), names) != hash_name:
                raise _invalid("key condition must start with partition key equality")
            partition = values[match.group(2)]["S"]

            def accept(sort: str) -> bool:
                rest = match.group(3)
                if rest is None:
                    return True
                for pattern in (_BEGINS, _BETWEEN, _ATOM):
                    found = pattern.match(rest)
                    if found and self._name(found.group(1), names) == range_name:
                        break
                else:
                    raise _invalid(f"unsupported sort key condition: {rest}")
                if pattern is _BEGINS:
                    return sort.startswith(values[found.group(2)]["S"])
                if pattern is _BETWEEN:
                    return values[found.group(2)]["S"] <= sort <= values[found.group(3)]["S"]
                bound = values[found.group(3)]["S"]
                return {
                    "=": sort == bound,
                    "<": sort < bound,
                    "<=": sort <= bound,
                    ">": sort > bound,
                    ">=": sort >= bound,
                }[found.group(2)]

            forward = kwargs.get("ScanIndexForward", True)
            rows = sorted(
                (
                    item
                    for item in table["items"].values()
                    if item.get(hash_name, {}).get("S") == partition
                    and range_name in item
                    and accept(item[range_name]["S"])
                ),
                key=lambda item: (item[range_name]["S"], item["pk"]["S"], item["sk"]["S"]),
                reverse=not forward,
            )
            start = kwargs.get("ExclusiveStartKey")
            if start is not None:
                if start.get(hash_name, {}).get("S") != partition:
                    raise _invalid("The provided starting key is outside query boundaries")
                position = (start[range_name]["S"], start["pk"]["S"], start["sk"]["S"])
                rows = [
                    item
                    for item in rows
                    if (
                        (item[range_name]["S"], item["pk"]["S"], item["sk"]["S"]) > position
                        if forward
                        else (item[range_name]["S"], item["pk"]["S"], item["sk"]["S"]) < position
                    )
                ]
            limit = kwargs.get("Limit")
            if limit is not None and (type(limit) is not int or limit < 1):
                raise _invalid("Limit must be a positive integer")
            page, used = [], 0
            for item in rows:
                if (limit is not None and len(page) >= limit) or (
                    page and used + _size(item) > MAX_QUERY_PAGE_BYTES
                ):
                    break
                page.append(deepcopy(item))
                used += _size(item)
            result = {"Items": page, "Count": len(page)}
            if len(page) < len(rows):
                last = page[-1]
                result["LastEvaluatedKey"] = {
                    name: last[name] for name in {"pk", "sk", hash_name, range_name}
                }
            return result
