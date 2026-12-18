"""Secret references and values.

A reference is built only from a deployment environment, a Resource Binding type and the
connection alias that binding carries. It is a name, never a location: no ARN, URL, host or
account appears in it. A value never appears in ``repr``, ``str``, comparison or pickling.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from re import fullmatch
from types import MappingProxyType

from ai_dlc.application.resource_bindings.models import ResourceType

from .errors import SecretMalformedError

_NAME = r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*"
_PREFIX = r"[a-z][a-z0-9-]{0,40}"
#: Fields a secret document may carry. Anything else fails the read rather than being passed on.
ALLOWED_FIELDS = frozenset(
    {
        "username",
        "password",
        "host",
        "port",
        "dbname",
        "token",
        "client_id",
        "client_secret",
        "base_url",
    }
)
#: Written by RDS-managed secrets; descriptive only, dropped on read.
_IGNORED = frozenset({"engine", "dbInstanceIdentifier", "dbClusterIdentifier"})
_CONTROL = "allowed_initiatives"
#: The hosts this credential may be sent to. Written by whoever writes the secret, so the
#: destination of a credential is decided where the credential is, not in configuration an
#: administrator can edit later.
_HOSTS = "allowed_hosts"
_HOST = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+"


@dataclass(frozen=True, slots=True)
class SecretRef:
    """``<prefix>/<environment>/connections/<resource type>/<alias>``."""

    prefix: str
    environment: str
    resource_type: ResourceType
    connection_alias: str

    def __post_init__(self) -> None:
        if not isinstance(self.resource_type, ResourceType):
            raise ValueError("unsupported resource type")
        if not isinstance(self.prefix, str) or fullmatch(_PREFIX, self.prefix) is None:
            raise ValueError("invalid secret prefix")
        for value in (self.environment, self.connection_alias):
            if not isinstance(value, str) or fullmatch(_NAME, value) is None or len(value) > 80:
                raise ValueError("invalid secret reference")

    @property
    def name(self) -> str:
        return "/".join(
            (
                self.prefix,
                self.environment,
                "connections",
                self.resource_type.value.replace("_", "-"),
                self.connection_alias,
            )
        )


@dataclass(frozen=True, slots=True)
class StoredSecret:
    """What a store returns: the raw document and the version that produced it."""

    document: str = field(repr=False)
    version_id: str


class ConnectionSecret:
    """Opaque credential set. Read a field with ``reveal``; nothing else exposes a value."""

    __slots__ = ("_fields", "version_id", "allowed_initiatives", "allowed_hosts")

    def __init__(
        self,
        fields: Mapping[str, str],
        version_id: str,
        allowed_initiatives: frozenset[str] | None = None,
        allowed_hosts: frozenset[str] | None = None,
    ) -> None:
        if not fields or any(
            name not in ALLOWED_FIELDS or not isinstance(value, str) or not value
            for name, value in fields.items()
        ):
            raise SecretMalformedError
        object.__setattr__(self, "_fields", MappingProxyType(dict(fields)))
        object.__setattr__(self, "version_id", version_id)
        object.__setattr__(self, "allowed_initiatives", allowed_initiatives)
        object.__setattr__(self, "allowed_hosts", allowed_hosts)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("ConnectionSecret is immutable")

    def reveal(self, name: str) -> str:
        """The one deliberate way to read a value. Call it at the point of use only."""
        try:
            return self._fields[name]
        except KeyError:
            raise SecretMalformedError from None

    def has(self, name: str) -> bool:
        return name in self._fields

    def __repr__(self) -> str:
        return f"ConnectionSecret(fields={sorted(self._fields)})"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("ConnectionSecret cannot be serialized")

    def __eq__(self, other: object) -> bool:
        return self is other

    def __hash__(self) -> int:
        return id(self)


def parse_secret(stored: StoredSecret) -> ConnectionSecret:
    """A flat JSON object of strings, plus the optional control lists ``allowed_initiatives``
    and ``allowed_hosts``."""
    try:
        document = json.loads(stored.document)
    except (TypeError, ValueError):
        raise SecretMalformedError from None
    if not isinstance(document, dict):
        raise SecretMalformedError
    allowed = document.pop(_CONTROL, None)
    if allowed is not None and (
        not isinstance(allowed, list)
        or not allowed
        or any(not isinstance(item, str) or fullmatch(_NAME, item) is None for item in allowed)
    ):
        raise SecretMalformedError
    hosts = document.pop(_HOSTS, None)
    if hosts is not None and (
        not isinstance(hosts, list)
        or not 1 <= len(hosts) <= 8
        or any(not isinstance(item, str) or fullmatch(_HOST, item) is None for item in hosts)
    ):
        raise SecretMalformedError
    fields = {
        # RDS-managed secrets store the port as a number.
        name: str(value) if type(value) is int else value
        for name, value in document.items()
        if name not in _IGNORED
    }
    return ConnectionSecret(
        fields,
        stored.version_id,
        frozenset(allowed) if allowed else None,
        frozenset(hosts) if hosts else None,
    )
