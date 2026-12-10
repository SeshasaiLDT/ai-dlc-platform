"""API Gateway HTTP API (payload format 2.0) in front of the ASGI host, on AWS Lambda (AIDLC-88).

This is a transport adapter and nothing else. It turns one API Gateway event into one ASGI
request for ``RuntimeApp`` and the response back into the proxy result. Authentication,
authorization, validation and error mapping stay in the host, so moving the control plane to a
container (uvicorn on ECS/Fargate or AgentCore) changes the entry point, not a domain contract.

Only ``GET /ping`` and ``POST /invocations`` exist behind it; any other route is the host's 404.
The bearer token is taken from the ``Authorization`` header only. Identity that API Gateway may
have attached to ``requestContext`` is ignored: the host validates the token itself.

Detached drive
--------------
API Gateway answers within 30 seconds; an agent run can take minutes. For the operations named in
``detached`` the adapter hands the *same* event to ``detach`` (an asynchronous self-invocation in
the deployed function) and answers at once with what is true right now: the result of the
``status`` operation paired with it. If the hand-off fails the caller gets 503 and nothing was
started. The detached invocation runs the original operation to completion within the Lambda
timeout; the durable execution state is what the browser then polls. A caller that is not
authorized is rejected by the synchronous status call before anything is handed off.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable, Mapping
from typing import Any

MAX_BODY_BYTES = 1_048_576
_DETACHED_FLAG = "aidlcDetached"


def _response(status: int, body: dict, headers: Mapping[str, str] | None = None) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", **(headers or {})},
        "body": json.dumps(body),
        "isBase64Encoded": False,
    }


class LambdaAdapter:
    def __init__(
        self,
        app,
        *,
        detach: Callable[[dict], None] | None = None,
        detached: Mapping[str, str] | None = None,
    ) -> None:
        self._app = app
        self._detach = detach
        # operation -> the status operation whose result answers the caller meanwhile
        self._detached = dict(detached or {}) if detach is not None else {}
        self._loop: asyncio.AbstractEventLoop | None = None

    # -- event -> ASGI --------------------------------------------------------------------

    @staticmethod
    def _body(event: dict) -> bytes | None:
        raw = event.get("body") or ""
        if not isinstance(raw, str):
            return None
        try:
            data = base64.b64decode(raw, validate=True) if event.get("isBase64Encoded") else None
        except ValueError:
            return None
        data = raw.encode() if data is None else data
        return data if len(data) <= MAX_BODY_BYTES else None

    async def _call(self, method: str, path: str, headers: dict[str, str], body: bytes):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
        }
        sent = False
        result: dict[str, Any] = {"status": 500, "headers": {}, "body": b""}

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                result["status"] = message["status"]
                result["headers"] = {
                    name.decode().lower(): value.decode()
                    for name, value in message.get("headers", ())
                }
            elif message["type"] == "http.response.body":
                result["body"] += message.get("body", b"")

        await self._app(scope, receive, send)
        return result

    def _run(self, coroutine):
        # One loop for the life of the execution environment: clients created on it stay usable.
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
        return self._loop.run_until_complete(coroutine)

    # -- handler --------------------------------------------------------------------------

    def __call__(self, event: dict, context: object = None) -> dict | None:
        if not isinstance(event, dict):
            return _response(400, {"error": "invalid_request"})
        if event.get(_DETACHED_FLAG) is True:
            # Asynchronous self-invocation: there is no caller to answer.
            return self._drive(event)
        if event.get("version") != "2.0":
            return _response(400, {"error": "invalid_request"})
        http = (event.get("requestContext") or {}).get("http") or {}
        method, path = http.get("method"), event.get("rawPath")
        if not isinstance(method, str) or not isinstance(path, str):
            return _response(400, {"error": "invalid_request"})
        headers = {
            str(name).lower(): str(value) for name, value in (event.get("headers") or {}).items()
        }
        body = self._body(event)
        if body is None:
            return _response(400, {"error": "invalid_request"})
        operation = self._operation(body) if method == "POST" and path == "/invocations" else None
        status_operation = self._detached.get(operation) if operation else None
        if status_operation is not None:
            return self._hand_off(event, headers, body, status_operation)
        result = self._run(self._call(method, path, headers, body))
        return self._proxy(result)

    @staticmethod
    def _operation(body: bytes) -> str | None:
        try:
            payload = json.loads(body)
        except ValueError:
            return None
        name = payload.get("operation") if isinstance(payload, dict) else None
        return name if isinstance(name, str) else None

    @staticmethod
    def _proxy(result: dict) -> dict:
        forwarded = {
            name: value
            for name, value in result["headers"].items()
            if name in {"content-type", "x-request-id", "x-trace-id"}
        }
        return {
            "statusCode": result["status"],
            "headers": {"cache-control": "no-store", **forwarded},
            "body": result["body"].decode(),
            "isBase64Encoded": False,
        }

    def _hand_off(self, event: dict, headers: dict, body: bytes, status_operation: str) -> dict:
        payload = json.loads(body)
        if set(payload) != {"operation", "request"}:
            # The host would refuse this envelope; refuse it here rather than queue it.
            return _response(400, {"error": "invalid_request"})
        probe = json.dumps({"operation": status_operation, "request": payload["request"]})
        # Authenticates and authorizes the caller for this exact task before anything is queued.
        before = self._run(self._call("POST", "/invocations", headers, probe.encode()))
        if before["status"] != 200:
            return self._proxy(before)
        try:
            started = json.loads(before["body"]).get("execution") is not None
        except (ValueError, AttributeError):
            started = False
        if not started:
            # Nothing to drive. The detached run could only fail where no caller would see it.
            return _response(409, {"error": "execution_required"})
        try:
            self._detach(
                {
                    _DETACHED_FLAG: True,
                    "headers": {"authorization": headers.get("authorization", "")},
                    "body": body.decode(),
                }
            )
        except Exception:  # noqa: BLE001 - nothing was started; say so
            return _response(503, {"error": "execution_dispatch_unavailable"})
        return self._proxy(before)

    def _drive(self, event: dict) -> None:
        headers = {
            "authorization": str((event.get("headers") or {}).get("authorization", "")),
            "content-type": "application/json",
        }
        body = event.get("body")
        if not isinstance(body, str):
            return None
        result = self._run(self._call("POST", "/invocations", headers, body.encode()))
        if result["status"] >= 500:
            # Lets Lambda's asynchronous retry policy and failure destination see the failure.
            # The status code is the only detail: bodies can carry request content.
            raise RuntimeError(f"detached operation failed with status {result['status']}")
        return None
