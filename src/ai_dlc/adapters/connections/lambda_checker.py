"""The control plane's side of connection validation: ask the validation function.

The control plane holds no permission to read a connection secret. To test a connection it
invokes a dedicated function, naming only the connection and the revision the administrator
is looking at. The function reads the connection itself, so nothing sent from here can choose
an endpoint or a secret. What comes back is a result code and, for discovery, target names;
it is parsed strictly and anything unexpected is "validation unavailable".
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from ai_dlc.application.connections.models import ERROR_CODES
from ai_dlc.application.connections.ports import DiscoveredTarget
from ai_dlc.application.connections.validation import CheckResult, CheckUnavailable, StaleCheck

_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_MAX_RESPONSE = 256_000


def _text(value, limit: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        raise ValueError
    return value


def parse_result(document: object, connection_id: str, expected_revision: int) -> CheckResult:
    """A response for exactly the connection and revision that was asked about, or an error."""
    if not isinstance(document, dict):
        raise CheckUnavailable
    status = document.get("status")
    if status == "stale":
        raise StaleCheck
    if status == "unavailable":
        code = document.get("code")
        raise CheckUnavailable(
            code
            if code in ("connection_not_found", "connection_storage_failed")
            else "validation_unavailable"
        )
    try:
        if status != "checked" or document["connection_id"] != connection_id:
            raise ValueError
        revision, endpoint, error = document["revision"], document["endpoint"], document["error"]
        if type(revision) is not int or revision != expected_revision:
            raise ValueError
        if not isinstance(endpoint, str) or _FINGERPRINT.fullmatch(endpoint) is None:
            raise ValueError
        if error is not None and error not in ERROR_CODES:
            raise ValueError
        version = document.get("secret_version")
        if version is not None:
            _text(version, 128)
        targets = []
        for item in document.get("targets") or ():
            attributes = item.get("attributes") or {}
            if not isinstance(attributes, dict) or len(attributes) > 8:
                raise ValueError
            targets.append(
                DiscoveredTarget(
                    _text(item["id"], 200),
                    _text(item["name"], 200),
                    {_text(key, 40): _text(value, 200) for key, value in attributes.items()},
                    item.get("writable") is True,
                )
            )
        if len(targets) > 50 or (error is not None and targets):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise CheckUnavailable from None
    return CheckResult(connection_id, revision, endpoint, error, version, tuple(targets))


class LambdaConnectionChecker:
    """``function_for(connection_id)`` names the function to ask, or None when there is none
    for that kind of connection (it is the validation function that decides what it serves)."""

    def __init__(self, lambda_client, function_for: Callable[[str], str | None]) -> None:
        self._lambda, self._function_for = lambda_client, function_for

    def _ask(self, connection_id: str, expected_revision: int, request: dict) -> CheckResult:
        try:
            function = self._function_for(connection_id)
        except Exception:
            raise CheckUnavailable("connection_storage_failed") from None
        if not function:
            raise CheckUnavailable
        payload = {
            **request,
            "connection_id": connection_id,
            "expected_revision": expected_revision,
        }
        try:
            response = self._lambda.invoke(
                FunctionName=function,
                InvocationType="RequestResponse",
                Payload=json.dumps(payload).encode(),
            )
            if response.get("FunctionError") or response.get("StatusCode") != 200:
                raise ValueError
            raw = response["Payload"].read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE:
                raise ValueError
            document = json.loads(raw)
        except Exception:
            # Throttled, timed out, crashed or unparseable: the cause is never echoed.
            raise CheckUnavailable from None
        return parse_result(document, connection_id, expected_revision)

    def validate(self, connection_id, *, expected_revision, refresh=False) -> CheckResult:
        return self._ask(
            connection_id, expected_revision, {"action": "validate", "refresh": bool(refresh)}
        )

    def discover(self, connection_id, *, expected_revision, query, limit) -> CheckResult:
        return self._ask(
            connection_id,
            expected_revision,
            {"action": "discover", "query": query, "limit": int(limit)},
        )
