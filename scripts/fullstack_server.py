"""Run the full platform stack locally for the browser suite (AIDLC-10). Never deploy this.

Starts the real ASGI host with the console services, orchestrator, persisted task flow and the
real hosted capability agents (see tests/support/fullstack.py for what is real and what is a
double). Adds a small `/__control/*` surface that only arranges test scenarios; it is not part of
the platform and exists only in this script.

    python scripts/fullstack_server.py [--port 8090]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import uvicorn  # noqa: E402
from support.fullstack import INITIATIVE, FullStack  # noqa: E402

from ai_dlc.application.connections.models import ERROR_CODES  # noqa: E402


class Controlled:
    """The platform host, plus scenario controls on a separate path prefix."""

    def __init__(self) -> None:
        self.stack = FullStack()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/__control/"):
            await self._control(scope, receive, send)
            return
        await self.stack.app(scope, receive, send)

    async def _control(self, scope, receive, send):
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        request = json.loads(body or b"{}")
        stack, action = self.stack, scope["path"].removeprefix("/__control/")
        if action == "reset-models":
            stack.reset_models()
            reply = {}
        elif action == "model":
            stack.models.enqueue(request["capability"], *request["replies"])
            reply = {}
        elif action == "seed-approval":
            approval_id = stack.seed_approval(request["workspace_id"], request["task_id"])
            reply = {"approval_id": approval_id, "initiative_id": INITIATIVE}
        elif action == "secret":
            # Stands in for creating or rotating a secret in AWS Secrets Manager.
            stack.connections.secret_store.rotate(request["name"], request["document"])
            reply = {}
        elif action == "provider":
            probe = stack.connections.probes.get(request["provider_id"])
            if probe is None or request.get("failure") not in (None, *ERROR_CODES):
                await self._send(send, 400, {"error": "invalid_control"})
                return
            probe.failure = request.get("failure")
            reply = {}
        elif action == "reset-connections":
            stack.reset_connections()
            reply = {}
        elif action == "model-calls":
            reply = {"calls": stack.models.calls}
        else:
            await self._send(send, 404, {"error": "unknown_control"})
            return
        await self._send(send, 200, reply)

    @staticmethod
    async def _send(send, status, payload):
        data = json.dumps(payload).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": data})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8090)
    arguments = parser.parse_args()
    # Loopback only: the stack has no real authentication.
    uvicorn.run(Controlled(), host="127.0.0.1", port=arguments.port, log_level="warning")


if __name__ == "__main__":
    main()
