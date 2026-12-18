"""Connections: a managed, secret-free description of one external system.

A connection is platform configuration. It names a provider, the non-secret settings that
provider needs (an HTTPS base URL, an organisation), which initiatives may bind it, the most
access any binding of it may use, and the *name* of the secret holding its credential. It never
holds a credential, and the secret name is not free text: it must be exactly the name this
deployment derives for the connection (see ``SecretRef``), so a record cannot be pointed at
another system's, another environment's or an unrelated secret.

An initiative uses a connection through a Resource Binding whose ``connection_alias`` is the
connection's ID. The binding stays the only thing agents' requests resolve through.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import Field, field_validator

from ai_dlc.application.agent_harness.models import ContractModel

ID_PATTERN = r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$"
#: Stable, content-free failure codes a validation may record. Nothing else is ever stored.
ERROR_CODES = frozenset(
    {
        "secret_not_found",
        "secret_access_denied",
        "secret_malformed",
        "secret_unavailable",
        "secret_missing_fields",
        # The secret does not say which hosts it may be sent to.
        "secret_endpoint_unbound",
        # The connection's host is not one the secret may be sent to.
        "endpoint_not_approved",
        # The secret does not allow every initiative the connection is offered to.
        "secret_initiatives_not_allowed",
        "credential_rejected",
        "permission_denied",
        "endpoint_not_found",
        "endpoint_unreachable",
        "endpoint_timeout",
        "unexpected_response",
        "rate_limited",
        "probe_not_available",
    }
)


class ConnectionKind(StrEnum):
    SOURCE_CONTROL = "source_control"
    WORK_TRACKING = "work_tracking"
    SERVICE_MANAGEMENT = "service_management"
    KNOWLEDGE = "knowledge"
    TEST_MANAGEMENT = "test_management"


class ConnectionStatus(StrEnum):
    ENABLED = "enabled"
    DISABLED = "disabled"


class ConnectionHealth(StrEnum):
    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"


class AccessMode(StrEnum):
    READ_ONLY = "read_only"
    READ_WRITE = "read_write"


def _utc(value: datetime | None) -> datetime | None:
    if value is not None and value.utcoffset() != timedelta(0):
        raise ValueError("timestamps must be UTC")
    return value


def endpoint_fingerprint(provider_id: str, settings) -> str:
    """Identifies where a connection points: its provider and every setting. Not a secret."""
    import hashlib
    import json

    canonical = json.dumps(
        [provider_id, sorted((str(k), str(v)) for k, v in dict(settings).items())],
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class Connection(ContractModel):
    connection_id: str = Field(pattern=ID_PATTERN, max_length=80)
    provider_id: str = Field(pattern=ID_PATTERN, max_length=40)
    display_name: str = Field(min_length=1, max_length=120)
    # Provider-specific, non-secret. Validated against the provider's field specifications.
    settings: dict[str, str] = Field(default_factory=dict, max_length=16)
    secret_ref: str = Field(min_length=1, max_length=400)
    access: AccessMode = AccessMode.READ_ONLY
    # Initiatives allowed to bind this connection. Empty: none may.
    initiatives: frozenset[str] = frozenset()
    status: ConnectionStatus = ConnectionStatus.ENABLED
    health: ConnectionHealth = ConnectionHealth.UNKNOWN
    last_validated_at: datetime | None = None
    last_error: str | None = None
    # Fingerprint of the endpoint the last successful validation ran against. The platform
    # sends a credential only to a validated endpoint: a new connection, or one whose settings
    # changed, is not used until it is tested again.
    validated_endpoint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # The secret version last read successfully, and when a different one was first seen.
    secret_version: str | None = Field(default=None, max_length=128)
    secret_rotated_at: datetime | None = None
    revision: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime

    @property
    def endpoint(self) -> str:
        return endpoint_fingerprint(self.provider_id, self.settings)

    @property
    def validation_required(self) -> bool:
        return self.validated_endpoint != self.endpoint

    @field_validator("last_error")
    @classmethod
    def known_error(cls, value: str | None) -> str | None:
        if value is not None and value not in ERROR_CODES:
            raise ValueError("unknown validation error code")
        return value

    @field_validator("initiatives")
    @classmethod
    def initiative_ids(cls, value: frozenset[str]) -> frozenset[str]:
        import re

        if len(value) > 200 or any(re.fullmatch(ID_PATTERN, item) is None for item in value):
            raise ValueError("invalid initiative id")
        return value

    @field_validator("last_validated_at", "secret_rotated_at", "created_at", "updated_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return _utc(value)


class ConnectionError(Exception):  # noqa: A001 - domain name; the builtin is not used here
    """``code`` is stable and content-free, like ``ConsoleError``."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class ConnectionExists(ConnectionError):
    def __init__(self) -> None:
        super().__init__("connection_exists")


class ConnectionConflict(ConnectionError):
    def __init__(self) -> None:
        super().__init__("stale_connection")
