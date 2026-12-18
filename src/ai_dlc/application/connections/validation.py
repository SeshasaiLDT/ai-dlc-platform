"""Live validation of a connection: the only administrative path that touches a credential.

``ConnectionChecker`` is the port connection administration calls. It names a connection and
the revision the administrator is looking at; it never passes an endpoint or a secret name.
The checker reads the stored connection itself and refuses if it is not at that revision, so
a result always describes one identified revision and endpoint, and whoever calls the checker
cannot make it send a credential anywhere the stored configuration and the secret do not both
allow.

``LocalConnectionChecker`` is the implementation. In AWS it runs inside the dedicated
validation function (``ai_dlc.deployment.connection_validator``), which is the only workload
besides the Gateway targets that can read connection secrets; the control plane reaches it
through ``LambdaConnectionChecker`` and holds no secret access itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ai_dlc.application.secrets import (
    ConnectionSecret,
    ConnectionSecrets,
    CredentialRejected,
    SecretAccessDeniedError,
    SecretError,
    SecretMalformedError,
    SecretNotFoundError,
)

from .catalog import ConnectionCatalog
from .models import ERROR_CODES, Connection
from .ports import ConnectionRepository, DiscoveredTarget, ProbeFailure
from .runtime import ConnectionUnavailable, endpoint_of, has_required_fields, require_bound


class StaleCheck(Exception):
    """The connection is not at the revision the caller named. Nothing was contacted."""


class CheckUnavailable(Exception):
    """No validation could be attempted (no connection, no checker, storage down)."""

    def __init__(self, code: str = "validation_unavailable"):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class CheckResult:
    """What was tested, and how it went. ``error`` is None or one of ``ERROR_CODES``."""

    connection_id: str
    revision: int
    endpoint: str  # fingerprint of the provider and settings that were contacted
    error: str | None
    secret_version: str | None = None
    targets: tuple[DiscoveredTarget, ...] = ()


class ConnectionChecker(Protocol):
    def validate(
        self, connection_id: str, *, expected_revision: int, refresh: bool = False
    ) -> CheckResult: ...

    def discover(
        self, connection_id: str, *, expected_revision: int, query: str | None, limit: int
    ) -> CheckResult: ...


class LocalConnectionChecker:
    def __init__(
        self,
        connections: ConnectionRepository,
        secrets: ConnectionSecrets,
        catalog: ConnectionCatalog,
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._connections, self._secrets, self._catalog = connections, secrets, catalog
        self._timeout = timeout_seconds

    def _load(self, connection_id: str, expected_revision: int) -> Connection:
        try:
            connection = self._connections.find(connection_id)
        except Exception:
            raise CheckUnavailable("connection_storage_failed") from None
        if connection is None:
            raise CheckUnavailable("connection_not_found")
        if connection.revision != expected_revision:
            raise StaleCheck
        return connection

    def _secret(self, descriptor, connection: Connection, *, refresh: bool) -> ConnectionSecret:
        return self._secrets.resolve_for(
            descriptor.resource_type,
            connection.connection_id,
            # None: the initiative list is checked below, so its failure has its own code.
            initiatives=frozenset(),
            refresh=refresh,
        )

    def _prepare(self, connection: Connection, *, refresh: bool):
        """(error, secret, probe): everything that is decided before any network call."""
        descriptor = self._catalog.find(connection.provider_id)
        if descriptor is None or descriptor.resource_type is None:
            return "probe_not_available", None, None
        # Before any secret is read: a checker that does not serve this kind of connection
        # says so without touching its credential.
        probe = self._catalog.probe(connection.provider_id)
        if probe is None:
            return "probe_not_available", None, None
        # The stored settings must still pass today's catalog and approved hosts.
        try:
            current = self._catalog.normalise(connection.provider_id, connection.settings)
        except Exception:  # noqa: BLE001
            return "endpoint_not_approved", None, None
        if current != dict(connection.settings):
            return "endpoint_not_approved", None, None
        try:
            secret = self._secret(descriptor, connection, refresh=refresh)
        except SecretNotFoundError:
            return "secret_not_found", None, None
        except SecretAccessDeniedError:
            return "secret_access_denied", None, None
        except SecretMalformedError:
            return "secret_malformed", None, None
        except SecretError:
            return "secret_unavailable", None, None
        if not has_required_fields(secret, descriptor.secret_fields):
            return "secret_missing_fields", secret, None
        if secret.allowed_initiatives is not None and not (
            connection.initiatives <= secret.allowed_initiatives
        ):
            return "secret_initiatives_not_allowed", secret, None
        try:
            require_bound(endpoint_of(connection), secret)
        except ConnectionUnavailable as refused:
            return refused.code, secret, None
        return None, secret, probe

    def _run(self, connection: Connection, *, refresh: bool, call) -> CheckResult:
        def result(error, secret, targets=()):
            return CheckResult(
                connection.connection_id,
                connection.revision,
                connection.endpoint,
                error,
                None if secret is None else secret.version_id,
                tuple(targets),
            )

        error, secret, probe = self._prepare(connection, refresh=refresh)
        if error is not None:
            return result(error, secret)
        endpoint = endpoint_of(connection)
        for attempt in (0, 1):
            try:
                return result(None, secret, call(probe, endpoint, secret) or ())
            except CredentialRejected:
                if attempt:
                    break
                # The cached credential may predate a rotation: read once more, then decide.
                error, fresh, probe = self._prepare(connection, refresh=True)
                if error is not None:
                    return result(error, fresh or secret)
                if fresh.version_id == secret.version_id:
                    break
                secret = fresh
            except ProbeFailure as failure:
                code = failure.code if failure.code in ERROR_CODES else "unexpected_response"
                return result(code, secret)
            except Exception:  # noqa: BLE001 - a probe's text never leaves this method
                return result("unexpected_response", secret)
        return result("credential_rejected", secret)

    def validate(
        self, connection_id: str, *, expected_revision: int, refresh: bool = False
    ) -> CheckResult:
        connection = self._load(connection_id, expected_revision)
        return self._run(
            connection,
            refresh=refresh,
            call=lambda probe, endpoint, secret: probe.validate(
                endpoint, secret, timeout=self._timeout
            ),
        )

    def discover(
        self, connection_id: str, *, expected_revision: int, query: str | None, limit: int
    ) -> CheckResult:
        connection = self._load(connection_id, expected_revision)
        bounded = max(1, min(int(limit), 50))
        return self._run(
            connection,
            refresh=False,
            call=lambda probe, endpoint, secret: tuple(
                probe.discover(endpoint, secret, query=query, limit=bounded, timeout=self._timeout)
            )[:bounded],
        )


class NoConnectionChecker:
    """A deployment without the validation function: every check says so."""

    def validate(self, connection_id, *, expected_revision, refresh=False):
        raise CheckUnavailable

    def discover(self, connection_id, *, expected_revision, query, limit):
        raise CheckUnavailable
