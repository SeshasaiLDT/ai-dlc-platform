"""The runtime's side of the AgentCore Gateway: one MCP ``tools/call`` per governed invocation.

``GatewayRuntimeAccess`` has already checked that the tool is offered to this session and has
issued the one-use invocation reference; it hands this transport the arguments with that
reference in them and the message ID the reference is bound to. This module sends exactly
that, as JSON-RPC over HTTPS, signed with the runtime's own IAM role (``sign`` is injected, so
this module has no SDK dependency), and returns the target's result object.

The Gateway is the only host called: the URL comes from deployment configuration, redirects
are not followed, and nothing in a response chooses another address. A response that is not a
well-formed result for *this* message ID is a failure, never a partial success. Neither the
invocation reference nor the response body is logged or put in an exception.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

import httpx

TARGETS = {"jira": "Jira", "servicenow": "ServiceNow", "git": "RemoteGit"}
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
#: (method, url, body) -> headers to send, including the signature.
Signer = Callable[[str, str, bytes], Mapping[str, str]]


class GatewayTransportError(RuntimeError):
    """Content-free. The governed tool call did not produce a usable result."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _message(text: str, content_type: str, message_id: str) -> dict:
    """The JSON-RPC response for our request, from a JSON body or an event stream."""
    candidates = []
    if "text/event-stream" in content_type:
        candidates = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    else:
        candidates = [text]
    for candidate in candidates:
        try:
            document = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(document, dict) and document.get("id") == message_id:
            return document
    raise GatewayTransportError("gateway_malformed_response")


def _result(document: dict) -> dict:
    if "error" in document:
        raise GatewayTransportError("gateway_rejected")
    result = document.get("result")
    if not isinstance(result, dict) or result.get("isError") is True:
        raise GatewayTransportError("gateway_tool_error")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for item in result.get("content") or ():
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                value = json.loads(item.get("text", ""))
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                return value
    raise GatewayTransportError("gateway_malformed_response")


class AgentCoreGatewayTransport:
    def __init__(
        self,
        url: str,
        *,
        sign: Signer,
        client_factory: Callable[[], httpx.Client],
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        if not url.startswith("https://"):
            raise ValueError("the gateway URL must be https")
        self._url, self._sign, self._factory = url, sign, client_factory
        self._max, self._client = max_response_bytes, None

    def invoke(
        self,
        tool_name: str,
        arguments: Mapping[str, object],
        *,
        context,
        message_id: str,
    ) -> dict[str, object]:
        target = TARGETS.get(tool_name.split("_", 1)[0])
        if target is None:
            raise GatewayTransportError("gateway_unknown_target")
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": message_id,
                "method": "tools/call",
                "params": {"name": f"{target}___{tool_name}", "arguments": dict(arguments)},
            },
            separators=(",", ":"),
        ).encode()
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            **self._sign("POST", self._url, body),
        }
        if self._client is None:
            self._client = self._factory()
        try:
            with self._client.stream(
                "POST",
                self._url,
                content=body,
                headers=headers,
                timeout=max(1.0, float(context.timeout_seconds)),
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise GatewayTransportError(
                        "gateway_denied"
                        if response.status_code in (401, 403)
                        else "gateway_unavailable"
                    )
                received = bytearray()
                for chunk in response.iter_bytes():
                    received.extend(chunk)
                    if len(received) > self._max:
                        raise GatewayTransportError("gateway_malformed_response")
                content_type = response.headers.get("content-type", "")
        except GatewayTransportError:
            raise
        except httpx.TimeoutException:
            raise GatewayTransportError("gateway_timeout") from None
        except httpx.HTTPError:
            raise GatewayTransportError("gateway_unavailable") from None
        try:
            text = bytes(received).decode()
        except UnicodeDecodeError:
            raise GatewayTransportError("gateway_malformed_response") from None
        return _result(_message(text, content_type, message_id))


def sigv4_signer(session, region: str, service: str = "bedrock-agentcore") -> Signer:
    """SigV4 with the workload's own credentials (``botocore.session.Session``)."""

    def sign(method: str, url: str, body: bytes) -> Mapping[str, str]:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        request = AWSRequest(
            method=method, url=url, data=body, headers={"content-type": "application/json"}
        )
        SigV4Auth(session.get_credentials(), service, region).add_auth(request)
        return {
            key: value for key, value in request.headers.items() if key.lower() != "content-type"
        }

    return sign
