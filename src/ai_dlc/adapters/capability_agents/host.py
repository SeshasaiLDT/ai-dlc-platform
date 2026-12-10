"""ASGI receiving boundary for one hosted capability agent (AgentCore convention).

``GET /ping`` answers health. ``POST /a2a`` accepts one A2A 1.0 JSON-RPC ``SendMessage`` and
returns the terminal task. ``GET /.well-known/agent-card.json`` returns the public Agent Card
when one is supplied (AgentCore's A2A contract requires it; the endpoint path is ``/`` there).
A bearer credential is authenticated *here*, before anything is parsed;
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
from a2a.server.tasks import TaskStore
from a2a.types import CancelTaskRequest, SendMessageRequest, SendMessageResponse, Task
from a2a.utils.errors import TaskNotCancelableError, TaskNotFoundError
from google.protobuf import json_format

from ai_dlc.application.authentication import BearerCredential
from ai_dlc.domain.identity import Principal

from .tasks import PrincipalUser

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
        preflight: Callable[[Principal, Any], dict[str, Any]],
        authorize_task: Callable[[Principal, Task], dict[str, Any]],
        tasks: TaskStore,
        *,
        endpoint_path: str = "/a2a",
        agent_card: dict[str, Any] | None = None,
    ) -> None:
        self._handler, self._authenticate, self._path = handler, authenticate, endpoint_path
        # Public by design: name, description, version and endpoint. Nothing initiative-specific.
        self._card = agent_card
        self._preflight, self._authorize_task, self._tasks = preflight, authorize_task, tasks

    async def __call__(self, scope: dict[str, Any], receive, send) -> None:
        if scope["type"] != "http":
            return
        if scope["path"] == "/ping" and scope["method"] == "GET":
            status, body = 200, {"status": "Healthy"}
        elif (
            scope["path"] == "/.well-known/agent-card.json"
            and scope["method"] == "GET"
            and self._card is not None
        ):
            status, body = 200, self._card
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
            user = PrincipalUser(principal)  # the SDK owner scope is the authenticated principal
            if method == "SendMessage":
                state = self._preflight(principal, params)
                call = ServerCallContext(user=user, state={"principal": principal, **state})
                result = await self._handler.on_message_send(params, call)
                # SendMessage answers with the protocol's `SendMessageResponse` envelope, so the
                # official SDK client (the orchestrator's) can parse it. CancelTask answers a bare
                # Task.
                result = (
                    SendMessageResponse(task=result)
                    if isinstance(result, Task)
                    else SendMessageResponse(message=result)
                )
            else:
                result = await self._cancel(principal, user, params)
            return 200, {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": json_format.MessageToDict(result) if result is not None else None,
            }
        except (TaskNotFoundError, TaskNotCancelableError) as error:
            if isinstance(error, TaskNotFoundError):
                return 404, {"error": "task_not_found"}
            return 409, {"error": "task_not_cancelable"}
        except _Rejected as rejected:
            return rejected.status, {"error": rejected.code}
        except PermissionError:
            return 403, {"error": "authorization_failed"}
        except ValueError:
            return 400, {"error": "invalid_request"}
        except Exception:  # noqa: BLE001 - nothing internal is exposed to the caller
            return 500, {"error": "server_error"}

    async def _cancel(self, principal: Principal, user: PrincipalUser, params):
        """Cancel only a task this principal owns, whose initiative they may still act in.

        Ownership and initiative come from the persisted task, never from the payload. A task that
        is missing, owned by someone else, or no longer authorized answers identically.
        """
        probe = ServerCallContext(user=user, state={"principal": principal})
        task = await self._tasks.get(params.id, probe)
        if task is None:
            raise _Rejected(404, "task_not_found")
        try:
            state = self._authorize_task(principal, task)
        except Exception:
            raise _Rejected(404, "task_not_found") from None
        call = ServerCallContext(user=user, state={"principal": principal, **state})
        return await self._handler.on_cancel_task(params, call)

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
