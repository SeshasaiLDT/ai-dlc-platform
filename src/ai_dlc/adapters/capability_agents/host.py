"""ASGI receiving boundary for one hosted capability agent (AgentCore convention).

``GET /ping`` answers health. ``POST /a2a`` accepts one A2A 1.0 JSON-RPC ``SendMessage`` and
returns the terminal task. A bearer credential is authenticated *here*, before anything is parsed;
the resulting principal travels only in the SDK's server call context state, which no message
field can set. Callers learn nothing beyond a stable error code.

Only the terminal request/response subset the harness adapter implements is served: no streaming,
no push notifications, no task listing. ``CancelTask`` is passed to the official request handler.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.types import CancelTaskRequest, SendMessageRequest
from google.protobuf import json_format

from ai_dlc.application.authentication import BearerCredential
from ai_dlc.domain.identity import Principal

MAX_BODY_BYTES = 1_048_576
Authenticate = Callable[[BearerCredential], Principal]
_METHODS = {"SendMessage": SendMessageRequest, "CancelTask": CancelTaskRequest}


class _Rejected(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status, self.code = status, code


class CapabilityHostApp:
    def __init__(
        self,
        handler: DefaultRequestHandler,
        authenticate: Authenticate,
        preflight: Callable[[Principal, Any], None],
        *,
        endpoint_path: str = "/a2a",
    ) -> None:
        self._handler, self._authenticate, self._path = handler, authenticate, endpoint_path
        self._preflight = preflight

    async def __call__(self, scope: dict[str, Any], receive, send) -> None:
        if scope["type"] != "http":
            return
        if scope["path"] == "/ping" and scope["method"] == "GET":
            status, body = 200, {"status": "Healthy"}
        elif scope["path"] == self._path and scope["method"] == "POST":
            status, body = await self._invoke(scope, receive)
        else:
            status, body = 404, {"error": "not_found"}
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": json.dumps(body).encode()})

    async def _invoke(self, scope, receive) -> tuple[int, dict]:
        try:
            principal = self._principal(scope)
            payload = await self._payload(receive)
            method, params, request_id = self._parse(payload)
            self._preflight(principal, params)
            call = ServerCallContext(state={"principal": principal})
            if method == "SendMessage":
                result = await self._handler.on_message_send(params, call)
            else:
                result = await self._handler.on_cancel_task(params, call)
            return 200, {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": json_format.MessageToDict(result) if result is not None else None,
            }
        except _Rejected as rejected:
            return rejected.status, {"error": rejected.code}
        except PermissionError:
            return 403, {"error": "authorization_failed"}
        except ValueError:
            return 400, {"error": "invalid_request"}
        except Exception:  # noqa: BLE001 - nothing internal is exposed to the caller
            return 500, {"error": "server_error"}

    def _principal(self, scope) -> Principal:
        try:
            header = dict(scope.get("headers", [])).get(b"authorization", b"").decode()
            if not header.startswith("Bearer ") or len(header) == 7:
                raise ValueError("missing credential")
            return self._authenticate(BearerCredential(header[7:]))
        except Exception:
            raise _Rejected(401, "authentication_failed") from None

    @staticmethod
    async def _payload(receive) -> dict:
        data = bytearray()
        while True:
            message = await receive()
            data.extend(message.get("body", b""))
            if len(data) > MAX_BODY_BYTES:
                raise _Rejected(413, "payload_too_large")
            if not message.get("more_body"):
                break
        try:
            payload = json.loads(bytes(data))
        except ValueError:
            raise _Rejected(400, "invalid_request") from None
        if not isinstance(payload, dict):
            raise _Rejected(400, "invalid_request")
        return payload

    @staticmethod
    def _parse(payload: dict):
        method, params = payload.get("method"), payload.get("params")
        if (
            payload.get("jsonrpc") != "2.0"
            or method not in _METHODS
            or not isinstance(params, dict)
        ):
            raise _Rejected(400, "invalid_request")
        try:
            wire = json_format.ParseDict(params, _METHODS[method]())
        except json_format.ParseError:
            raise _Rejected(400, "invalid_request") from None
        return method, wire, payload.get("id")
