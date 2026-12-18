"""The one outbound HTTP boundary every live provider adapter and probe goes through.

Trust boundary: the host is always the connection's validated ``base_url``; a provider response
or a caller argument only ever becomes a percent-encoded path segment, a query value or a JSON
body. Redirects are never followed, a response is read up to a fixed size and within the
caller's deadline, and a failed response's body is never read. What leaves this module on
failure is a content-free ``HttpFailure`` (or ``CredentialRejected`` for a 401, so a rotated
secret is re-read once): no URL, header, status text or response text is ever attached, and
the transport exception is dropped rather than chained because it references the request.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from threading import Lock
from time import monotonic
from typing import Any
from urllib.parse import quote

import httpx

from ai_dlc.application.connections.ports import ConnectionEndpoint
from ai_dlc.application.connections.runtime import ConnectionRuntime, ConnectionUnavailable
from ai_dlc.application.resource_bindings.models import ResourceType
from ai_dlc.application.secrets import ConnectionSecret, CredentialRejected

ClientFactory = Callable[[], httpx.Client]

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
USER_AGENT = "ai-dlc-platform"
_CORRELATION = re.compile(r"[A-Za-z0-9._:-]{1,128}")


class FailureKind(StrEnum):
    UNAUTHORIZED = "unauthorized"  # connection unusable or credential refused
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    REJECTED = "rejected"  # 400/409/422: the provider refused this request as stated
    RATE_LIMITED = "rate_limited"
    UPSTREAM = "upstream"  # 5xx
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    MALFORMED = "malformed"


class HttpFailure(Exception):
    """Content-free: carries a kind and nothing from the request or the response."""

    def __init__(self, kind: FailureKind) -> None:
        self.kind = kind
        super().__init__(kind.value)


@dataclass(frozen=True, slots=True)
class Upstream:
    """One operation's destination, credential headers and deadline."""

    base_url: str
    headers: Mapping[str, str] = field(repr=False)
    deadline: float
    correlation_id: str = ""


@dataclass(frozen=True, slots=True)
class Reply:
    status: int
    body: Any = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)


def upstream(
    base_url: str, headers: Mapping[str, str], *, timeout: float, correlation_id: str = ""
) -> Upstream:
    return Upstream(base_url.rstrip("/"), dict(headers), monotonic() + timeout, correlation_id)


def basic(username: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode("ascii")


def bearer(token: str) -> str:
    return "Bearer " + token


def classify(status: int, headers: Mapping[str, str]) -> FailureKind | None:
    """The single status mapping. ``None`` is success; a 401 is handled by the caller."""
    if 200 <= status < 300:
        return None
    if status == 403:
        # GitHub reports an exhausted or secondary rate limit as 403 with these headers.
        if "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0":
            return FailureKind.RATE_LIMITED
        return FailureKind.FORBIDDEN
    if status in (404, 410):
        return FailureKind.NOT_FOUND
    if status in (400, 409, 422):
        return FailureKind.REJECTED
    if status == 429:
        return FailureKind.RATE_LIMITED
    if status >= 500:
        return FailureKind.UPSTREAM
    # Includes every 3xx: a redirect is an answer we did not ask for, never a new destination.
    return FailureKind.MALFORMED


def _url(base_url: str, segments: Sequence[str]) -> str:
    for segment in segments:
        if not isinstance(segment, str) or segment in ("", ".", ".."):
            raise HttpFailure(FailureKind.REJECTED)
    return base_url + "".join("/" + quote(segment, safe="") for segment in segments)


class ProviderHttp:
    def __init__(
        self, client_factory: ClientFactory, *, max_response_bytes: int = MAX_RESPONSE_BYTES
    ) -> None:
        self._factory = client_factory
        self._max = max_response_bytes
        self._client: httpx.Client | None = None
        self._lock = Lock()

    def _shared_client(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                self._client = self._factory()
            return self._client

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            client.close()

    def request(
        self,
        target: Upstream,
        method: str,
        segments: Sequence[str],
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: object | None = None,
        form: Mapping[str, str] | None = None,
    ) -> Reply:
        url = _url(target.base_url, segments)
        headers = {**target.headers, "User-Agent": USER_AGENT}
        if _CORRELATION.fullmatch(target.correlation_id):
            headers["X-Correlation-Id"] = target.correlation_id
        remaining = target.deadline - monotonic()
        if remaining <= 0:
            raise HttpFailure(FailureKind.TIMEOUT)
        failure: FailureKind | None = None
        rejected = False
        status = 0
        raw = b""
        reply_headers: dict[str, str] = {}
        try:
            client = self._shared_client()
            request = client.build_request(
                method,
                url,
                params=params,
                json=json_body,
                data=form,
                headers=headers,
                timeout=remaining,
            )
            response = client.send(request, stream=True, follow_redirects=False)
            try:
                status = response.status_code
                reply_headers = {key.lower(): value for key, value in response.headers.items()}
                if status == 401:
                    rejected = True
                else:
                    failure = classify(status, reply_headers)
                if not rejected and failure is None:
                    chunks: list[bytes] = []
                    size = 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > self._max:
                            failure = FailureKind.MALFORMED
                            break
                        if monotonic() > target.deadline:
                            failure = FailureKind.TIMEOUT
                            break
                        chunks.append(chunk)
                    raw = b"".join(chunks)
            finally:
                response.close()
        except httpx.TimeoutException:
            failure = FailureKind.TIMEOUT
        except httpx.DecodingError:
            failure = FailureKind.MALFORMED
        except httpx.HTTPError:
            failure = FailureKind.UNREACHABLE
        # Raised here, outside the handlers, so no exception that references the request (and
        # with it the credential header) is chained to what callers see.
        if rejected:
            raise CredentialRejected()
        if failure is not None:
            raise HttpFailure(failure)
        body: Any = None
        if raw.strip():
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                failure = FailureKind.MALFORMED
        if failure is not None:
            raise HttpFailure(failure)
        return Reply(status, body, reply_headers)


def use_connection[T](
    runtime: ConnectionRuntime,
    resource_type: ResourceType,
    provider_id: str,
    context: Any,
    *,
    write: bool,
    call: Callable[[ConnectionEndpoint, ConnectionSecret], T],
    failure: Callable[[FailureKind], Exception],
) -> T:
    """Run ``call`` through the runtime's checks and turn every outcome into ``failure(kind)``.

    ``context`` is a provider context (binding, initiative). The runtime only checks the
    resource type, so the provider is checked here: a GitLab connection must never receive a
    request shaped for GitHub, credential included.
    """

    def checked(endpoint: ConnectionEndpoint, secret: ConnectionSecret) -> T:
        if endpoint.provider_id != provider_id:
            raise ConnectionUnavailable("connection_type_mismatch")
        return call(endpoint, secret)

    kind: FailureKind
    try:
        return runtime.use(
            resource_type,
            context.binding.connection_alias,
            initiative_id=context.initiative_id,
            write=write,
            call=checked,
        )
    except (ConnectionUnavailable, CredentialRejected):
        kind = FailureKind.UNAUTHORIZED
    except HttpFailure as exc:
        kind = exc.kind
    except (ValueError, LookupError, TypeError, AttributeError):
        # The provider answered 2xx with a shape the normalised models do not accept.
        kind = FailureKind.MALFORMED
    raise failure(kind)


def text(value: object, limit: int = 255) -> str | None:
    """A provider string trimmed to a model's bound; anything else is absent."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:limit]
