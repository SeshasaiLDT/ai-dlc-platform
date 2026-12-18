"""Storage and probing ports for connections."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from ai_dlc.application.secrets import ConnectionSecret

from .models import AccessMode, Connection


class ConnectionRepository(Protocol):
    """Durable, shared configuration. Every write is one conditional step.

    * ``insert`` writes only if no connection has that ID, else ``ConnectionExists``.
    * ``replace`` writes only if the stored revision equals ``expected_revision``, else
      ``ConnectionConflict``. ``connection.revision`` must be ``expected_revision + 1``.
    * Any other failure may leave the outcome unknown; callers re-read before retrying.
    """

    def insert(self, connection: Connection) -> None: ...

    def find(self, connection_id: str) -> Connection | None: ...

    def list_all(self) -> tuple[Connection, ...]: ...

    def replace(self, connection: Connection, *, expected_revision: int) -> None: ...


@dataclass(frozen=True, slots=True)
class ConnectionEndpoint:
    """What a provider adapter may know about where it is calling. No credential."""

    connection_id: str
    provider_id: str
    settings: Mapping[str, str]
    access: AccessMode

    @property
    def base_url(self) -> str:
        return self.settings["base_url"].rstrip("/")


class ProbeFailure(Exception):
    """A validation or discovery failed. ``code`` is one of ``models.ERROR_CODES``."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class DiscoveredTarget:
    """Something an initiative can be pointed at: a repository, a project, a table."""

    id: str
    name: str
    # Provider-neutral facts for the form, e.g. {"owner": "acme", "repository": "billing"}.
    attributes: Mapping[str, str] = field(default_factory=dict)
    writable: bool | None = None


class ConnectionProbe(Protocol):
    """One provider's live check. Implementations raise ``ProbeFailure`` and nothing else, and
    raise ``CredentialRejected`` (from ``application.secrets``) when the remote refuses the
    credential, so a rotated secret is re-read once."""

    def validate(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, *, timeout: float
    ) -> None: ...

    def discover(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        *,
        query: str | None,
        limit: int,
        timeout: float,
    ) -> tuple[DiscoveredTarget, ...]: ...
