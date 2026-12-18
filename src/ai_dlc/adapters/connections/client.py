"""The outbound HTTP client live provider adapters and probes share in a deployment.

A connection's URL is validated when it is stored and again before use, but a name is not an
address: the DNS answer for an approved host can change between the check and the connection
(rebinding), or simply point inside the network. So the address is checked where the socket
is opened:

* the host is resolved once, every address in the answer must be public, and the socket is
  connected to one of exactly those addresses (never resolved a second time);
* only port 443, only TLS, with the certificate verified against the host name;
* no redirects, no proxy, and nothing read from the process environment;
* bounded waits and a bounded connection pool.

The adapters build every URL from the connection's own base URL (``http.py``), so a response
cannot name another destination; this module makes sure the one destination is a real, public
server.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
from collections.abc import Callable, Iterable

import httpcore
import httpx

Resolver = Callable[[str, int], Iterable[str]]


class AddressNotAllowed(httpcore.ConnectError):
    """The host resolved to an address a provider connection may not reach."""


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # ``is_global`` excludes private, loopback, link-local (169.254.169.254 among them),
    # carrier-grade NAT, documentation, multicast, reserved and unspecified ranges.
    return ip.is_global and not ip.is_multicast


def _resolve(host: str, port: int) -> list[str]:
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    return [item[4][0] for item in found]


def resolve_public(host: str, port: int, resolve: Resolver = _resolve) -> list[str]:
    """The addresses a connection to ``host`` may use: all of them public, or none.

    One policy for every outbound connection a provider credential can travel on. An answer
    that mixes a public and an internal address is refused whole, so a retry cannot land on
    the internal one. Only port 443 is allowed.
    """
    if port != 443:
        raise AddressNotAllowed("port")
    try:
        addresses = list(dict.fromkeys(resolve(host, port)))
    except OSError:
        raise httpcore.ConnectError("unresolved") from None
    if not addresses or not all(is_public(address) for address in addresses):
        raise AddressNotAllowed("address")
    return addresses


class PublicOnlyBackend(httpcore.NetworkBackend):
    """Connects only to public addresses, and to the address that was checked."""

    def __init__(
        self, resolve: Resolver = _resolve, inner: httpcore.NetworkBackend | None = None
    ) -> None:
        self._resolve, self._inner = resolve, inner or httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        addresses = resolve_public(host, port, self._resolve)
        failure: Exception | None = None
        for address in addresses[:4]:
            try:
                return self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as error:
                failure = error
        raise httpcore.ConnectError("unreachable") from failure

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AddressNotAllowed("unix socket")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def guarded_transport(
    resolve: Resolver = _resolve, inner: httpcore.NetworkBackend | None = None
) -> httpx.HTTPTransport:
    limits = httpx.Limits(max_connections=20, max_keepalive_connections=10)
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    transport = httpx.HTTPTransport(verify=context, limits=limits, trust_env=False, retries=0)
    # httpx offers no hook for the network backend; its transport is a thin wrapper around
    # this pool, built here with the same settings plus the guarded backend. TLS is still
    # negotiated for, and verified against, the host name in the URL, not the address.
    transport._pool = httpcore.ConnectionPool(
        ssl_context=context,
        max_connections=limits.max_connections,
        max_keepalive_connections=limits.max_keepalive_connections,
        keepalive_expiry=limits.keepalive_expiry,
        http1=True,
        http2=False,
        retries=0,
        network_backend=PublicOnlyBackend(resolve, inner),
    )
    return transport


class _HttpsOnly(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme != "https" or url.port not in (None, 443) or url.userinfo:
            raise httpx.UnsupportedProtocol("https only")
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


def provider_http_client(
    resolve: Resolver = _resolve, inner: httpcore.NetworkBackend | None = None
) -> httpx.Client:
    return httpx.Client(
        transport=_HttpsOnly(guarded_transport(resolve, inner)),
        follow_redirects=False,
        max_redirects=0,
        timeout=httpx.Timeout(10.0, connect=5.0),
        trust_env=False,
    )
