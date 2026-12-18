"""Resolve a Resource Binding's connection alias to credentials, for trusted adapters only.

Resolution, every time:

1. the caller names a resource type, a connection alias and the initiative it is acting for
   (all three come from a resolved Resource Binding, never from an agent or a request);
2. the alias becomes a secret name under this deployment's prefix and environment;
3. the store returns the current version, or the cached one while it is fresh;
4. a secret that lists ``allowed_initiatives`` is refused to any other initiative, so a
   binding pointed at another initiative's dedicated connection yields nothing.

Rotation: values are cached for a short time. ``with_rotation`` retries an operation exactly
once with a freshly read secret when the remote system rejects the cached credential, and only
when the secret's version actually changed. A rejected current credential is a real failure.
"""

from collections.abc import Awaitable, Callable
from threading import Lock
from time import monotonic
from typing import TypeVar

from ai_dlc.application.resource_bindings.models import ResourceType

from .errors import SecretAccessDeniedError, SecretError, SecretUnavailableError
from .models import ConnectionSecret, SecretRef, parse_secret
from .ports import SecretStore

T = TypeVar("T")


class CredentialRejected(Exception):
    """Raised by an adapter when the remote system refused the credential it was given."""


class ConnectionSecrets:
    def __init__(
        self,
        store: SecretStore,
        *,
        environment: str,
        prefix: str = "aidlc",
        allowed_types: frozenset[ResourceType] = frozenset(ResourceType),
        ttl_seconds: float = 300.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError("ttl must not be negative")
        # Validates prefix and environment once; the alias is checked per reference.
        SecretRef(prefix, environment, ResourceType.JIRA, "probe")
        self._store, self._environment, self._prefix = store, environment, prefix
        # Defence in depth beside IAM: a workload is composed with only the types it serves.
        self._allowed_types = frozenset(allowed_types)
        self._ttl, self._clock = ttl_seconds, clock
        self._cache: dict[str, tuple[float, ConnectionSecret]] = {}
        self._lock = Lock()

    def resolve(
        self,
        resource_type: ResourceType,
        connection_alias: str,
        *,
        initiative_id: str,
        refresh: bool = False,
    ) -> ConnectionSecret:
        if resource_type not in self._allowed_types:
            raise SecretAccessDeniedError
        try:
            name = SecretRef(self._prefix, self._environment, resource_type, connection_alias).name
        except ValueError:
            raise SecretAccessDeniedError from None
        secret = None if refresh else self._cached(name)
        if secret is None:
            try:
                secret = parse_secret(self._store.get(name))
            except SecretError:
                raise
            except Exception:
                raise SecretUnavailableError from None
            with self._lock:
                self._cache[name] = (self._clock(), secret)
        if secret.allowed_initiatives is not None and (
            initiative_id not in secret.allowed_initiatives
        ):
            raise SecretAccessDeniedError
        return secret

    def resolve_for(
        self,
        resource_type: ResourceType,
        connection_alias: str,
        *,
        initiatives: frozenset[str],
        refresh: bool = False,
    ) -> ConnectionSecret:
        """For validating a connection before any initiative uses it.

        A secret that lists ``allowed_initiatives`` is returned only when every initiative the
        connection is offered to is on that list, so a connection cannot be validated (or
        offered) more widely than its credential allows.
        """
        if resource_type not in self._allowed_types:
            raise SecretAccessDeniedError
        try:
            name = SecretRef(self._prefix, self._environment, resource_type, connection_alias).name
        except ValueError:
            raise SecretAccessDeniedError from None
        secret = None if refresh else self._cached(name)
        if secret is None:
            try:
                secret = parse_secret(self._store.get(name))
            except SecretError:
                raise
            except Exception:
                raise SecretUnavailableError from None
            with self._lock:
                self._cache[name] = (self._clock(), secret)
        if secret.allowed_initiatives is not None and not (
            frozenset(initiatives) <= secret.allowed_initiatives
        ):
            raise SecretAccessDeniedError
        return secret

    def reference(self, resource_type: ResourceType, connection_alias: str) -> str:
        """The only secret name a connection of this type and alias may use here."""
        return SecretRef(self._prefix, self._environment, resource_type, connection_alias).name

    def _cached(self, name: str) -> ConnectionSecret | None:
        with self._lock:
            entry = self._cache.get(name)
        if entry is None or self._clock() - entry[0] > self._ttl:
            return None
        return entry[1]

    def with_rotation(
        self,
        resource_type: ResourceType,
        connection_alias: str,
        *,
        initiative_id: str,
        use: Callable[[ConnectionSecret], T],
    ) -> T:
        secret = self.resolve(resource_type, connection_alias, initiative_id=initiative_id)
        try:
            return use(secret)
        except CredentialRejected:
            fresh = self.resolve(
                resource_type, connection_alias, initiative_id=initiative_id, refresh=True
            )
            if fresh.version_id == secret.version_id:
                raise
            return use(fresh)

    async def with_rotation_async(
        self,
        resource_type: ResourceType,
        connection_alias: str,
        *,
        initiative_id: str,
        use: Callable[[ConnectionSecret], Awaitable[T]],
    ) -> T:
        secret = self.resolve(resource_type, connection_alias, initiative_id=initiative_id)
        try:
            return await use(secret)
        except CredentialRejected:
            fresh = self.resolve(
                resource_type, connection_alias, initiative_id=initiative_id, refresh=True
            )
            if fresh.version_id == secret.version_id:
                raise
            return await use(fresh)
