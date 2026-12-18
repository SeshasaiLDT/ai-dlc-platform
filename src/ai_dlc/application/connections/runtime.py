"""How a live provider adapter reaches its system: endpoint and credential, checked every call.

Adapters never read connection records or secrets themselves. They ask ``ConnectionRuntime``
with what a resolved Resource Binding gave them (type, alias, initiative) and whether the call
writes. The runtime refuses when the connection is missing, disabled, of another type, not
assigned to that initiative, read-only for a write, or pointed at an endpoint that has not
been validated; only then is the secret read, and it is used only if the secret itself names
the host it is about to be sent to. Every call reads the connection record again: disabling a
connection stops the next call even while its credential is still cached. The
callback runs with the credential and is retried once with a re-read secret if the remote
system rejects it and the stored version has changed (rotation).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from ai_dlc.application.resource_bindings.models import ResourceType
from ai_dlc.application.secrets import ConnectionSecret, ConnectionSecrets, SecretError

from .catalog import ConnectionCatalog
from .models import AccessMode, Connection, ConnectionStatus
from .ports import ConnectionEndpoint, ConnectionRepository

T = TypeVar("T")


class ConnectionUnavailable(Exception):
    """Content-free. Adapters map it to their ``UPSTREAM_AUTH_CONFIGURATION`` failure."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def endpoint_of(connection: Connection) -> ConnectionEndpoint:
    return ConnectionEndpoint(
        connection.connection_id,
        connection.provider_id,
        dict(connection.settings),
        connection.access,
    )


def bound_host(endpoint: ConnectionEndpoint) -> str | None:
    """The host a credential would be sent to, or None when the provider has no URL setting
    (a database connection, whose host is itself part of the secret)."""
    from urllib.parse import urlsplit

    url = endpoint.settings.get("base_url")
    return None if url is None else (urlsplit(url).hostname or "").lower()


def require_bound(endpoint: ConnectionEndpoint, secret: ConnectionSecret) -> None:
    """The secret itself must name the host it is about to be sent to.

    The connection's URL is configuration an administrator can edit; the secret is written out
    of band by whoever holds the credential. Requiring the two to agree means an edited URL
    can never carry an existing credential to a host its owner did not approve.
    """
    host = bound_host(endpoint)
    if host is None:
        return
    if secret.allowed_hosts is None:
        raise ConnectionUnavailable("secret_endpoint_unbound")
    if host not in secret.allowed_hosts:
        raise ConnectionUnavailable("endpoint_not_approved")


def has_required_fields(secret: ConnectionSecret, alternatives) -> bool:
    return any(all(secret.has(name) for name in fields) for fields in alternatives)


class ConnectionRuntime:
    def __init__(
        self,
        connections: ConnectionRepository,
        secrets: ConnectionSecrets,
        catalog: ConnectionCatalog,
    ) -> None:
        self._connections, self._secrets, self._catalog = connections, secrets, catalog

    def endpoint(
        self,
        resource_type: ResourceType,
        connection_alias: str,
        *,
        initiative_id: str,
        write: bool = False,
    ) -> ConnectionEndpoint:
        try:
            connection = self._connections.find(connection_alias)
        except Exception:
            raise ConnectionUnavailable("connection_store_unavailable") from None
        if connection is None:
            raise ConnectionUnavailable("connection_not_found")
        descriptor = self._catalog.find(connection.provider_id)
        if descriptor is None or descriptor.resource_type is not resource_type:
            raise ConnectionUnavailable("connection_type_mismatch")
        if connection.status is not ConnectionStatus.ENABLED:
            raise ConnectionUnavailable("connection_disabled")
        if initiative_id not in connection.initiatives:
            raise ConnectionUnavailable("connection_not_assigned")
        if write and connection.access is not AccessMode.READ_WRITE:
            raise ConnectionUnavailable("connection_read_only")
        if connection.validation_required:
            # New, or pointed somewhere else since it was last tested.
            raise ConnectionUnavailable("connection_unvalidated")
        # The stored URL is validated again against today's catalog and approved hosts, so
        # narrowing the approved list takes effect without editing every connection.
        try:
            if self._catalog.normalise(connection.provider_id, connection.settings) != dict(
                connection.settings
            ):
                raise ConnectionUnavailable("endpoint_not_approved")
        except ConnectionUnavailable:
            raise
        except Exception:
            raise ConnectionUnavailable("endpoint_not_approved") from None
        return endpoint_of(connection)

    def use(
        self,
        resource_type: ResourceType,
        connection_alias: str,
        *,
        initiative_id: str,
        write: bool,
        call: Callable[[ConnectionEndpoint, ConnectionSecret], T],
    ) -> T:
        endpoint = self.endpoint(
            resource_type, connection_alias, initiative_id=initiative_id, write=write
        )
        required = self._catalog.get(endpoint.provider_id).secret_fields

        def checked(secret: ConnectionSecret) -> T:
            if not has_required_fields(secret, required):
                raise ConnectionUnavailable("secret_missing_fields")
            require_bound(endpoint, secret)
            return call(endpoint, secret)

        try:
            return self._secrets.with_rotation(
                resource_type, connection_alias, initiative_id=initiative_id, use=checked
            )
        except SecretError:
            raise ConnectionUnavailable("secret_unavailable") from None
