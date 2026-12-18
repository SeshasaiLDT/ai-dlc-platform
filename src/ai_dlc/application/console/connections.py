"""Connection administration: the catalog, connections, their health and their assignments.

Who may do what
    A platform administrator manages connections (create, edit, enable, disable, rotate) and may
    act for any initiative. An initiative administrator (``initiative.policy.manage``) sees the
    connections offered to their initiative, tests them, and assigns them to the logical
    resources their Initiative Profile declares. Nobody else gets anything but a refusal.

What is stored
    A connection holds a provider, validated non-secret settings and the *name* of its secret.
    That name must be exactly what this deployment derives for the connection, so it cannot
    point at another system's or another environment's credential. No operation here accepts or
    returns a credential, and a failed validation is recorded as one of a fixed set of codes,
    never as provider text.

Assignments
    Assigning a connection to an initiative writes a Resource Binding through
    ``ResourceBindingRegistry`` (the store agents' tool calls already resolve through), with an
    access ceiling. Read/write is refused unless the connection is read/write *and* the
    initiative's profile enables writes for that system. Runtime writes still pass tool policy
    and human approval exactly as before; an assignment grants nothing by itself.

Concurrency and audit follow ``InitiativeAdmin``: every change carries the revision the caller
saw and is a conditional write, and each change writes a ``..._requested`` event before the
write and its outcome after (``audit_recorded: false`` when the outcome could not be recorded).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import Field

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.audit.models import Actor
from ai_dlc.application.audit.trail import AuditError
from ai_dlc.application.authorization import AdminAction, AuthorizationRequest
from ai_dlc.application.authorization.decisions import PlatformAuthorizationRequest
from ai_dlc.application.connections.catalog import (
    ConnectionCatalog,
    InvalidSettings,
    ProviderDescriptor,
)
from ai_dlc.application.connections.models import (
    ERROR_CODES,
    ID_PATTERN,
    AccessMode,
    Connection,
    ConnectionConflict,
    ConnectionExists,
    ConnectionHealth,
    ConnectionStatus,
)
from ai_dlc.application.connections.validation import (
    CheckResult,
    CheckUnavailable,
    ConnectionChecker,
    NoConnectionChecker,
    StaleCheck,
)
from ai_dlc.application.planning.models import Identifier
from ai_dlc.application.resource_bindings import (
    GitRepositoryBinding,
    JiraBinding,
    KnowledgeBinding,
    ResourceBinding,
    ResourceBindingKey,
    ResourceType,
    ServiceNowBinding,
)
from ai_dlc.application.resource_bindings.errors import (
    BindingAuditError,
    BindingConflictError,
    BindingExistsError,
    BindingIsolationError,
    BindingNotFoundError,
)
from ai_dlc.application.resource_bindings.models import (
    BindingStatus,
    KnowledgeIsolation,
    MetadataFilter,
    ResourceAccess,
)
from ai_dlc.domain.identity import AdminPermission, Principal
from ai_dlc.domain.initiative import InitiativeProfile
from ai_dlc.domain.initiative.enums import RepositoryAccess

from .errors import ConsoleError

ConnectionId = Field(pattern=ID_PATTERN, max_length=80)
BINDABLE = (
    ResourceType.GIT_REPOSITORY,
    ResourceType.JIRA,
    ResourceType.SERVICENOW,
    ResourceType.KNOWLEDGE,
)


# -- requests -------------------------------------------------------------------------------


class Scope(ContractModel):
    # Required for an initiative administrator; a platform administrator may leave it out.
    initiative_id: Identifier | None = None


class ConnectionRef(Scope):
    connection_id: str = ConnectionId


class CreateConnection(ContractModel):
    connection_id: str = ConnectionId
    provider_id: str = Field(pattern=ID_PATTERN, max_length=40)
    display_name: str = Field(min_length=1, max_length=120)
    settings: dict[str, str] = Field(default_factory=dict, max_length=16)
    secret_ref: str = Field(min_length=1, max_length=400)
    access: AccessMode = AccessMode.READ_ONLY
    initiatives: tuple[Identifier, ...] = Field(default=(), max_length=200)


class UpdateConnection(ContractModel):
    connection_id: str = ConnectionId
    display_name: str = Field(min_length=1, max_length=120)
    settings: dict[str, str] = Field(default_factory=dict, max_length=16)
    access: AccessMode
    initiatives: tuple[Identifier, ...] = Field(default=(), max_length=200)
    expected_revision: int = Field(ge=1, strict=True)


class SetConnectionStatus(ContractModel):
    connection_id: str = ConnectionId
    enabled: bool
    expected_revision: int = Field(ge=1, strict=True)


class RotateConnection(ContractModel):
    connection_id: str = ConnectionId


class ListTargets(ConnectionRef):
    query: str | None = Field(default=None, min_length=1, max_length=100)


class AssignmentScope(ContractModel):
    initiative_id: Identifier


class AssignConnection(AssignmentScope):
    connection_id: str = ConnectionId
    logical_resource_id: str = Field(pattern=ID_PATTERN, max_length=80)
    access: AccessMode = AccessMode.READ_ONLY
    target: dict[str, str | None] = Field(default_factory=dict, max_length=8)
    # None creates the assignment; otherwise the revision the administrator saw.
    expected_revision: int | None = Field(default=None, ge=1, strict=True)
    # The connection revision the chosen target was discovered from (``connection.targets``).
    connection_revision: int | None = Field(default=None, ge=1, strict=True)


class UnassignConnection(AssignmentScope):
    resource_type: ResourceType
    logical_resource_id: str = Field(pattern=ID_PATTERN, max_length=80)
    expected_revision: int = Field(ge=1, strict=True)


# -- views ----------------------------------------------------------------------------------


class SettingView(ContractModel):
    name: str
    label: str
    kind: str
    required: bool
    default: str | None
    help: str


class ProviderView(ContractModel):
    provider_id: str
    label: str
    kind: str
    resource_type: str | None
    target_kind: str
    access_modes: tuple[str, ...]
    settings: tuple[SettingView, ...]
    secret_fields: tuple[tuple[str, ...], ...]
    credential_help: str
    # Where the credential must be stored; ``{connection_id}`` is the connection's ID.
    secret_ref_template: str | None
    testable: bool


class CatalogView(ContractModel):
    providers: tuple[ProviderView, ...]


class ConnectionView(ContractModel):
    connection_id: str
    provider_id: str
    provider_label: str
    kind: str
    resource_type: str | None
    display_name: str
    settings: dict[str, str]
    secret_ref: str
    access: str
    initiatives: tuple[str, ...]
    status: str
    health: str
    last_validated_at: str | None
    last_error: str | None
    secret_version: str | None
    secret_rotated_at: str | None
    # True for a new connection and after its settings change: the platform will not send
    # the credential to this endpoint until a test of it succeeds.
    validation_required: bool = False
    revision: int
    created_at: str
    updated_at: str
    # Set on change only. False: committed, but the audit outcome could not be recorded.
    audit_recorded: bool | None = None


class ConnectionList(ContractModel):
    items: tuple[ConnectionView, ...]


class TargetView(ContractModel):
    id: str
    name: str
    attributes: dict[str, str]
    writable: bool | None


class TargetList(ContractModel):
    connection_id: str
    connection_revision: int
    items: tuple[TargetView, ...]


class SlotView(ContractModel):
    """A logical resource the initiative's active profile declares and that can be bound."""

    resource_type: str
    logical_resource_id: str
    label: str
    write_allowed: bool


class AssignmentView(ContractModel):
    initiative_id: str
    resource_type: str
    logical_resource_id: str
    connection_id: str
    provider_id: str | None
    access: str
    status: str
    target: dict[str, str | None]
    revision: int
    updated_at: str
    audit_recorded: bool | None = None


class RetrievalView(ContractModel):
    """How this deployment searches bound knowledge. Deployment configuration; read-only here."""

    mode: Literal["semantic", "hybrid"]
    reranking: bool
    embedding_profile: str
    embedding_dimensions: int
    candidates_per_leg: int
    rerank_candidates: int


class AssignmentList(ContractModel):
    items: tuple[AssignmentView, ...]
    slots: tuple[SlotView, ...]
    retrieval: RetrievalView | None


# -- helpers --------------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def slots_of(profile: InitiativeProfile) -> tuple[SlotView, ...]:
    slots: list[SlotView] = []
    integrations, policies = profile.integrations, profile.policies
    if integrations.git.enabled:
        for repository in integrations.git.repositories:
            name = "/".join(part for part in (repository.owner, repository.name) if part)
            slots.append(
                SlotView(
                    resource_type=ResourceType.GIT_REPOSITORY.value,
                    logical_resource_id=repository.id,
                    label=f"{repository.id} ({name})",
                    write_allowed=policies.git_write.enabled
                    and repository.access is RepositoryAccess.READ_WRITE,
                )
            )
    if integrations.jira.enabled:
        slots.append(
            SlotView(
                resource_type=ResourceType.JIRA.value,
                logical_resource_id="jira",
                label="Jira projects " + ", ".join(integrations.jira.projects),
                write_allowed=policies.jira_write.enabled,
            )
        )
    if integrations.servicenow.enabled:
        slots.append(
            SlotView(
                resource_type=ResourceType.SERVICENOW.value,
                logical_resource_id="servicenow",
                label="ServiceNow " + ", ".join(integrations.servicenow.scopes),
                write_allowed=policies.servicenow_write.enabled,
            )
        )
    for source in profile.knowledge.sources:
        if source.enabled:
            slots.append(
                SlotView(
                    resource_type=ResourceType.KNOWLEDGE.value,
                    logical_resource_id=source.id,
                    label=source.description or source.id,
                    write_allowed=False,
                )
            )
    return tuple(slots)


@dataclass(frozen=True)
class _Caller:
    principal: Principal
    platform: bool
    initiative_id: str | None
    profile: InitiativeProfile | None
    initiative_revision: int | None


@dataclass(frozen=True)
class _Change:
    caller: _Caller
    target_type: str
    target_id: str
    initiative_id: str | None
    correlation_id: str


class ConnectionAdmin:
    def __init__(
        self,
        access,
        authorization,
        initiatives,
        connections,
        catalog: ConnectionCatalog,
        secrets,
        bindings,
        audit=None,
        *,
        environment: str,
        retrieval: RetrievalView | None = None,
        checker: ConnectionChecker | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._access, self._authorization, self._initiatives = access, authorization, initiatives
        self._connections, self._catalog, self._secrets = connections, catalog, secrets
        self._bindings, self._audit, self._environment = bindings, audit, environment
        self._retrieval, self._clock = retrieval, clock
        # ``secrets`` is used only to derive the one valid secret name; this service never
        # reads a secret. Live checks go through the checker.
        self._checker = checker or NoConnectionChecker()

    # -- authorization ----------------------------------------------------------------------

    def is_platform_admin(self, principal: Principal) -> bool:
        if not isinstance(principal, Principal):
            return False
        try:
            return self._authorization.evaluate(PlatformAuthorizationRequest(principal)).allowed
        except Exception:  # noqa: BLE001 - an unanswerable check is a denial
            return False

    def authorize(
        self, principal: Principal, initiative_id: str | None, *, platform_only: bool = False
    ) -> _Caller:
        """A platform administrator, or the administrator of ``initiative_id``; else refuse."""
        return self._caller(principal, initiative_id, platform_only=platform_only)

    def _caller(
        self, principal: Principal, initiative_id: str | None, *, platform_only: bool = False
    ) -> _Caller:
        if not isinstance(principal, Principal):
            raise ConsoleError("authorization_failed")
        if self.is_platform_admin(principal):
            if initiative_id is None:
                return _Caller(principal, True, None, None, None)
            try:
                registered = self._initiatives.get(initiative_id)
            except Exception:
                raise ConsoleError("invalid_initiative") from None
            return _Caller(
                principal, True, initiative_id, registered.profile, registered.current_revision
            )
        if platform_only or initiative_id is None:
            raise ConsoleError("authorization_failed")
        trusted = self._access.trusted(principal, initiative_id)
        try:
            self._authorization.require(
                AuthorizationRequest(
                    principal=principal,
                    initiative_id=initiative_id,
                    action=AdminAction(AdminPermission.INITIATIVE_POLICY_MANAGE),
                ),
                profile=trusted.resolution.profile,
                initiative_revision=trusted.initiative_revision,
            )
        except Exception:
            raise ConsoleError("authorization_failed") from None
        return _Caller(
            principal, False, initiative_id, trusted.resolution.profile, trusted.initiative_revision
        )

    # -- audit ------------------------------------------------------------------------------

    def _change(
        self, caller: _Caller, target_type: str, target_id: str, initiative_id: str | None
    ) -> _Change:
        return _Change(caller, target_type, target_id, initiative_id, uuid4().hex)

    def _event(self, change: _Change, action: str, result: str, details, reason_code=None):
        return self._audit.event(
            actor=Actor.user(change.caller.principal),
            action=action,
            target_type=change.target_type,
            target_id=change.target_id,
            initiative_id=change.initiative_id,
            result=result,
            reason_code=reason_code,
            correlation_id=change.correlation_id,
            initiative_revision=change.caller.initiative_revision
            if change.initiative_id is not None
            else None,
            details=details,
        )

    def _intend(self, change: _Change, action: str, details) -> None:
        """Before the write. Raising here guarantees nothing changed."""
        if self._audit is None:
            raise ConsoleError("audit_unavailable")
        try:
            self._audit.record(self._event(change, action, "unknown", details))
        except AuditError:
            raise ConsoleError("audit_unavailable") from None

    def _outcome(self, change, action, result, details, reason_code=None) -> bool:
        if self._audit is None:
            return False
        return self._audit.try_record(self._event(change, action, result, details, reason_code))

    # -- reads ------------------------------------------------------------------------------

    def _find(self, connection_id: str) -> Connection:
        try:
            connection = self._connections.find(connection_id)
        except Exception:
            raise ConsoleError("connection_storage_failed") from None
        if connection is None:
            raise ConsoleError("connection_not_found")
        return connection

    def _visible(self, caller: _Caller, connection: Connection) -> Connection:
        """An initiative administrator learns only of connections offered to their initiative."""
        if not caller.platform and caller.initiative_id not in connection.initiatives:
            raise ConsoleError("connection_not_found")
        return connection

    def _descriptor(self, provider_id: str) -> ProviderDescriptor:
        descriptor = self._catalog.find(provider_id)
        if descriptor is None:
            raise ConsoleError("invalid_provider")
        return descriptor

    def _view(self, caller: _Caller, connection: Connection, *, audit_recorded=None):
        descriptor = self._catalog.find(connection.provider_id)
        offered = sorted(connection.initiatives)
        if not caller.platform:
            offered = [item for item in offered if item == caller.initiative_id]
        return ConnectionView(
            connection_id=connection.connection_id,
            provider_id=connection.provider_id,
            provider_label=descriptor.label if descriptor else connection.provider_id,
            kind=descriptor.kind.value if descriptor else "unknown",
            resource_type=descriptor.resource_type.value
            if descriptor and descriptor.resource_type
            else None,
            display_name=connection.display_name,
            settings=dict(connection.settings),
            secret_ref=connection.secret_ref,
            access=connection.access.value,
            initiatives=tuple(offered),
            status=connection.status.value,
            health=connection.health.value,
            last_validated_at=_iso(connection.last_validated_at),
            last_error=connection.last_error,
            secret_version=connection.secret_version,
            secret_rotated_at=_iso(connection.secret_rotated_at),
            validation_required=connection.validation_required,
            revision=connection.revision,
            created_at=_iso(connection.created_at),
            updated_at=_iso(connection.updated_at),
            audit_recorded=audit_recorded,
        )

    def catalog(self, request: Scope, principal: Principal) -> CatalogView:
        self._caller(principal, request.initiative_id)
        providers = []
        for descriptor in self._catalog.list():
            template = None
            if descriptor.resource_type is not None:
                template = self._secrets.reference(descriptor.resource_type, "placeholder")
                template = template.removesuffix("placeholder") + "{connection_id}"
            providers.append(
                ProviderView(
                    provider_id=descriptor.provider_id,
                    label=descriptor.label,
                    kind=descriptor.kind.value,
                    resource_type=descriptor.resource_type.value
                    if descriptor.resource_type
                    else None,
                    target_kind=descriptor.target_kind,
                    access_modes=tuple(mode.value for mode in descriptor.access_modes),
                    settings=tuple(
                        SettingView(
                            name=spec.name,
                            label=spec.label,
                            kind=spec.kind,
                            required=spec.required,
                            default=spec.default,
                            help=spec.help,
                        )
                        for spec in descriptor.settings
                    ),
                    secret_fields=descriptor.secret_fields,
                    credential_help=descriptor.credential_help,
                    secret_ref_template=template,
                    testable=self._catalog.probe(descriptor.provider_id) is not None,
                )
            )
        return CatalogView(providers=tuple(providers))

    def list(self, request: Scope, principal: Principal) -> ConnectionList:
        caller = self._caller(principal, request.initiative_id)
        try:
            records = self._connections.list_all()
        except Exception:
            raise ConsoleError("connection_storage_failed") from None
        return ConnectionList(
            items=tuple(
                self._view(caller, item)
                for item in records
                if caller.platform or caller.initiative_id in item.initiatives
            )
        )

    def get(self, request: ConnectionRef, principal: Principal) -> ConnectionView:
        caller = self._caller(principal, request.initiative_id)
        return self._view(caller, self._visible(caller, self._find(request.connection_id)))

    # -- connection changes (platform administrators) -----------------------------------------

    def _checked(self, provider_id: str, settings, access: AccessMode, initiatives):
        descriptor = self._descriptor(provider_id)
        if descriptor.resource_type is None:
            raise ConsoleError("invalid_provider")
        try:
            normalised = self._catalog.normalise(provider_id, settings)
        except InvalidSettings:
            raise ConsoleError("invalid_settings") from None
        if access not in descriptor.access_modes:
            raise ConsoleError("invalid_access")
        for initiative_id in initiatives:
            try:
                self._initiatives.get(initiative_id)
            except Exception:
                raise ConsoleError("invalid_initiative") from None
        return descriptor, normalised

    def create(self, request: CreateConnection, principal: Principal) -> ConnectionView:
        caller = self._caller(principal, None, platform_only=True)
        descriptor, settings = self._checked(
            request.provider_id, request.settings, request.access, request.initiatives
        )
        if request.secret_ref != self._secrets.reference(
            descriptor.resource_type, request.connection_id
        ):
            raise ConsoleError("invalid_secret_ref")
        now = self._clock().astimezone(UTC)
        connection = Connection(
            connection_id=request.connection_id,
            provider_id=request.provider_id,
            display_name=request.display_name.strip(),
            settings=settings,
            secret_ref=request.secret_ref,
            access=request.access,
            initiatives=frozenset(request.initiatives),
            revision=1,
            created_at=now,
            updated_at=now,
        )
        change = self._change(caller, "connection", connection.connection_id, None)
        details = {
            "provider_id": connection.provider_id,
            "access": connection.access.value,
            "initiatives": sorted(connection.initiatives),
        }
        self._intend(change, "connection.create_requested", details)
        try:
            self._connections.insert(connection)
        except ConnectionExists:
            self._outcome(change, "connection.create_failed", "failure", details, "exists")
            raise ConsoleError("connection_exists") from None
        except Exception:
            self._outcome(change, "connection.create_failed", "unknown", details, "storage")
            raise ConsoleError("connection_storage_failed") from None
        recorded = self._outcome(change, "connection.created", "success", details)
        return self._view(caller, connection, audit_recorded=recorded)

    def _active_bindings(self, connection: Connection) -> tuple[ResourceBinding, ...]:
        descriptor = self._catalog.find(connection.provider_id)
        found = []
        for initiative_id in sorted(connection.initiatives):
            try:
                bindings = self._bindings.list(
                    environment=self._environment, initiative_id=initiative_id
                )
            except Exception:
                raise ConsoleError("binding_storage_failed") from None
            found.extend(
                item
                for item in bindings
                if item.status is BindingStatus.ACTIVE
                and descriptor is not None
                and item.key.resource_type is descriptor.resource_type
                and getattr(item.details, "connection_alias", None) == connection.connection_id
            )
        return tuple(found)

    def _replace(self, change, action, current: Connection, updated: Connection, details):
        self._intend(change, f"{action}_requested", details)
        try:
            self._connections.replace(updated, expected_revision=current.revision)
        except ConnectionConflict:
            self._outcome(change, f"{action}_failed", "failure", details, "stale_connection")
            raise ConsoleError("stale_connection") from None
        except Exception:
            self._outcome(change, f"{action}_failed", "unknown", details, "storage")
            raise ConsoleError("connection_storage_failed") from None

    def update(self, request: UpdateConnection, principal: Principal) -> ConnectionView:
        caller = self._caller(principal, None, platform_only=True)
        current = self._find(request.connection_id)
        if current.revision != request.expected_revision:
            raise ConsoleError("stale_connection")
        _, settings = self._checked(
            current.provider_id, request.settings, request.access, request.initiatives
        )
        offered = frozenset(request.initiatives)
        # A change must not strand an assignment that is in use.
        for binding in self._active_bindings(current):
            if binding.key.initiative_id not in offered or (
                request.access is AccessMode.READ_ONLY and binding.access is ResourceAccess.WRITE
            ):
                raise ConsoleError("connection_in_use")
        moved = settings != current.settings
        updated = current.model_copy(
            update={
                "display_name": request.display_name.strip(),
                "settings": settings,
                "access": request.access,
                "initiatives": offered,
                # Health describes the endpoint that was validated, not a new one.
                "health": ConnectionHealth.UNKNOWN if moved else current.health,
                "last_error": None if moved else current.last_error,
                "revision": current.revision + 1,
                "updated_at": self._clock().astimezone(UTC),
            }
        )
        change = self._change(caller, "connection", current.connection_id, None)
        details = {
            "access": updated.access.value,
            "initiatives": sorted(offered),
            "settings_changed": moved,
            # The credential is not sent to a changed endpoint until it is tested again.
            "validation_required": updated.validation_required,
            "from_revision": current.revision,
        }
        self._replace(change, "connection.update", current, updated, details)
        recorded = self._outcome(change, "connection.updated", "success", details)
        return self._view(caller, updated, audit_recorded=recorded)

    def set_status(self, request: SetConnectionStatus, principal: Principal) -> ConnectionView:
        """Disabling is the stop switch: it is never refused because the connection is in use."""
        caller = self._caller(principal, None, platform_only=True)
        current = self._find(request.connection_id)
        if current.revision != request.expected_revision:
            raise ConsoleError("stale_connection")
        status = ConnectionStatus.ENABLED if request.enabled else ConnectionStatus.DISABLED
        if current.status is status:
            return self._view(caller, current)
        updated = current.model_copy(
            update={
                "status": status,
                "revision": current.revision + 1,
                "updated_at": self._clock().astimezone(UTC),
            }
        )
        change = self._change(caller, "connection", current.connection_id, None)
        details = {"status": status.value, "from_revision": current.revision}
        self._replace(change, "connection.status_change", current, updated, details)
        recorded = self._outcome(change, f"connection.{status.value}", "success", details)
        return self._view(caller, updated, audit_recorded=recorded)

    # -- validation and rotation --------------------------------------------------------------

    def _checked_revision(self, change, action: str, run) -> CheckResult:
        """Run a live check. ``stale_connection`` if the connection moved before it started."""
        try:
            return run()
        except StaleCheck:
            self._outcome(change, action, "failure", {}, "stale_connection")
            raise ConsoleError("stale_connection") from None
        except CheckUnavailable as unavailable:
            code = unavailable.code if unavailable.code.startswith("connection_") else None
            self._outcome(change, action, "unknown", {}, code or "validation_unavailable")
            raise ConsoleError(code or "validation_unavailable") from None
        except Exception:
            self._outcome(change, action, "unknown", {}, "validation_unavailable")
            raise ConsoleError("validation_unavailable") from None

    def _record_check(self, change, action: str, connection: Connection, result: CheckResult):
        """Store a result on exactly the revision and endpoint it was obtained from.

        The write is conditional on that revision. If another administrator changed the
        connection while the check ran, the result describes something that no longer exists:
        it is discarded, never applied to the newer record, and the caller is told to reload.
        """
        if (
            result.connection_id != connection.connection_id
            or result.revision != connection.revision
            or result.endpoint != connection.endpoint
            or (result.error is not None and result.error not in ERROR_CODES)
        ):
            self._outcome(change, action, "failure", {}, "stale_connection")
            raise ConsoleError("stale_connection")
        now, version, error = self._clock().astimezone(UTC), result.secret_version, result.error
        rotated = version is not None and connection.secret_version not in (None, version)
        updated = connection.model_copy(
            update={
                "health": ConnectionHealth.HEALTHY if error is None else ConnectionHealth.UNHEALTHY,
                "last_validated_at": now,
                "last_error": error,
                # Only a success approves the endpoint for use; a failure leaves the previous
                # approval (of a possibly different endpoint) as it was.
                "validated_endpoint": result.endpoint
                if error is None
                else connection.validated_endpoint,
                "secret_version": version or connection.secret_version,
                "secret_rotated_at": now if rotated else connection.secret_rotated_at,
                "revision": connection.revision + 1,
                "updated_at": now,
            }
        )
        try:
            self._connections.replace(updated, expected_revision=connection.revision)
        except ConnectionConflict:
            self._outcome(change, action, "failure", {}, "stale_connection")
            raise ConsoleError("stale_connection") from None
        except Exception:
            self._outcome(change, action, "unknown", {}, "storage")
            raise ConsoleError("connection_storage_failed") from None
        return updated, rotated

    def test(self, request: ConnectionRef, principal: Principal) -> ConnectionView:
        """A failed check is a result, not an error: it is returned as ``unhealthy``."""
        caller = self._caller(principal, request.initiative_id)
        connection = self._visible(caller, self._find(request.connection_id))
        change = self._change(caller, "connection", connection.connection_id, None)
        failed = "connection.validation_failed"
        result = self._checked_revision(
            change,
            failed,
            lambda: self._checker.validate(
                connection.connection_id, expected_revision=connection.revision
            ),
        )
        updated, _ = self._record_check(change, failed, connection, result)
        recorded = self._outcome(
            change,
            "connection.validated",
            "success" if result.error is None else "failure",
            {"health": updated.health.value, "revision": connection.revision},
            result.error,
        )
        return self._view(caller, updated, audit_recorded=recorded)

    def rotate(self, request: RotateConnection, principal: Principal) -> ConnectionView:
        """Pick up a credential rotated in the secret store now, and prove it works."""
        caller = self._caller(principal, None, platform_only=True)
        connection = self._find(request.connection_id)
        change = self._change(caller, "connection", connection.connection_id, None)
        self._intend(change, "connection.rotation_requested", {})
        failed = "connection.rotation_failed"
        result = self._checked_revision(
            change,
            failed,
            lambda: self._checker.validate(
                connection.connection_id, expected_revision=connection.revision, refresh=True
            ),
        )
        updated, rotated = self._record_check(change, failed, connection, result)
        recorded = self._outcome(
            change,
            "connection.rotated",
            "success" if result.error is None else "failure",
            {"version_changed": rotated, "health": updated.health.value},
            result.error,
        )
        return self._view(caller, updated, audit_recorded=recorded)

    def targets(self, request: ListTargets, principal: Principal) -> TargetList:
        caller = self._caller(principal, request.initiative_id)
        connection = self._visible(caller, self._find(request.connection_id))
        if connection.status is not ConnectionStatus.ENABLED:
            raise ConsoleError("connection_disabled")
        if self._descriptor(connection.provider_id).resource_type is None:
            raise ConsoleError("connection_test_failed")
        try:
            result = self._checker.discover(
                connection.connection_id,
                expected_revision=connection.revision,
                query=request.query,
                limit=50,
            )
        except StaleCheck:
            raise ConsoleError("stale_connection") from None
        except CheckUnavailable as unavailable:
            if unavailable.code.startswith("connection_"):
                raise ConsoleError(unavailable.code) from None
            raise ConsoleError("validation_unavailable") from None
        except Exception:
            raise ConsoleError("validation_unavailable") from None
        if result.error is not None or result.revision != connection.revision:
            # Why it failed is what ``connection.test`` records; nothing of it is echoed here.
            raise ConsoleError("connection_test_failed")
        return TargetList(
            # The connection and revision these targets were read from: an assignment that
            # names them is refused if the connection has changed since.
            connection_id=connection.connection_id,
            connection_revision=connection.revision,
            items=tuple(
                TargetView(
                    id=str(item.id)[:200],
                    name=str(item.name)[:200],
                    attributes={
                        str(key)[:40]: str(value)[:200]
                        for key, value in list(item.attributes.items())[:8]
                    },
                    writable=item.writable,
                )
                for item in result.targets[:50]
            ),
        )

    # -- assignments ----------------------------------------------------------------------------

    def _assignment(self, binding: ResourceBinding, *, audit_recorded=None) -> AssignmentView:
        details = binding.details
        target: dict[str, str | None] = {}
        if isinstance(details, GitRepositoryBinding):
            target = {"owner": details.owner, "repository": details.repository}
        elif isinstance(details, KnowledgeBinding):
            target = {
                "table": details.table,
                "namespace": details.namespace,
                "isolation": details.isolation.value,
            }
        try:
            connection = self._connections.find(details.connection_alias)
        except Exception:  # noqa: BLE001 - the provider label is a convenience
            connection = None
        return AssignmentView(
            initiative_id=binding.key.initiative_id,
            resource_type=binding.key.resource_type.value,
            logical_resource_id=binding.key.logical_resource_id,
            connection_id=details.connection_alias,
            provider_id=connection.provider_id if connection else None,
            access=(
                AccessMode.READ_WRITE
                if binding.access is ResourceAccess.WRITE
                else AccessMode.READ_ONLY
            ).value,
            status=binding.status.value,
            target=target,
            revision=binding.revision,
            updated_at=_iso(binding.updated_at),
            audit_recorded=audit_recorded,
        )

    def assignments(self, request: AssignmentScope, principal: Principal) -> AssignmentList:
        caller = self._caller(principal, request.initiative_id)
        try:
            bindings = self._bindings.list(
                environment=self._environment, initiative_id=request.initiative_id
            )
        except Exception:
            raise ConsoleError("binding_storage_failed") from None
        return AssignmentList(
            items=tuple(
                self._assignment(item) for item in bindings if item.key.resource_type in BINDABLE
            ),
            slots=slots_of(caller.profile),
            retrieval=self._retrieval,
        )

    def _details(self, descriptor, request: AssignConnection, profile: InitiativeProfile):
        target, connection_id = request.target, request.connection_id
        kind = descriptor.resource_type
        try:
            if kind is ResourceType.GIT_REPOSITORY:
                if descriptor.git_provider is not profile.integrations.git.provider:
                    raise ConsoleError("provider_mismatch")
                return GitRepositoryBinding(
                    descriptor.git_provider,
                    connection_id,
                    target.get("owner"),
                    target.get("repository"),
                )
            if kind is ResourceType.JIRA:
                return JiraBinding(connection_id, connection_id)
            if kind is ResourceType.SERVICENOW:
                return ServiceNowBinding(connection_id, connection_id)
            isolation = KnowledgeIsolation(target.get("isolation"))
            filters = (
                (MetadataFilter("initiative_id", request.initiative_id),)
                if isolation is KnowledgeIsolation.FILTERED_SHARED_LOCATION
                else ()
            )
            return KnowledgeBinding(
                connection_id, target.get("table"), isolation, target.get("namespace"), filters
            )
        except (ValueError, TypeError):
            raise ConsoleError("invalid_target") from None

    def assign(self, request: AssignConnection, principal: Principal) -> AssignmentView:
        caller = self._caller(principal, request.initiative_id)
        connection = self._visible(caller, self._find(request.connection_id))
        if request.initiative_id not in connection.initiatives:
            raise ConsoleError("connection_not_assigned")
        if connection.status is not ConnectionStatus.ENABLED:
            raise ConsoleError("connection_disabled")
        descriptor = self._descriptor(connection.provider_id)
        if descriptor.resource_type is None:
            raise ConsoleError("invalid_provider")
        slot = next(
            (
                item
                for item in slots_of(caller.profile)
                if item.resource_type == descriptor.resource_type.value
                and item.logical_resource_id == request.logical_resource_id
            ),
            None,
        )
        if slot is None:
            raise ConsoleError("unknown_resource")
        if request.connection_revision not in (None, connection.revision):
            # The targets the administrator chose from were read from an earlier revision.
            raise ConsoleError("stale_connection")
        if request.access is AccessMode.READ_WRITE:
            if connection.access is not AccessMode.READ_WRITE:
                raise ConsoleError("connection_read_only")
            if not slot.write_allowed:
                raise ConsoleError("write_policy_disabled")
        details = self._details(descriptor, request, caller.profile)
        access = (
            ResourceAccess.WRITE if request.access is AccessMode.READ_WRITE else ResourceAccess.READ
        )
        key = ResourceBindingKey(
            self._environment,
            request.initiative_id,
            descriptor.resource_type,
            request.logical_resource_id,
        )
        change = self._change(
            caller,
            "resource_binding",
            f"{key.resource_type.value}:{key.logical_resource_id}",
            request.initiative_id,
        )
        planned = {
            "connection_id": connection.connection_id,
            "access": request.access.value,
            "created": request.expected_revision is None,
        }
        self._intend(change, "connection.assignment_requested", planned)
        failed, published = "connection.assignment_failed", True
        try:
            if request.expected_revision is None:
                binding = self._bindings.register(
                    key, details, correlation_id=change.correlation_id, access=access
                )
            else:
                binding = self._bindings.update(
                    key,
                    details,
                    expected_revision=request.expected_revision,
                    correlation_id=change.correlation_id,
                    access=access,
                )
        except BindingAuditError:
            # The registry committed, then could not publish its own event.
            binding, published = self._bindings.get(key), False
        except (BindingExistsError, BindingConflictError, BindingNotFoundError):
            self._outcome(change, failed, "failure", planned, "stale_assignment")
            raise ConsoleError("stale_assignment") from None
        except BindingIsolationError:
            self._outcome(change, failed, "failure", planned, "binding_isolation_conflict")
            raise ConsoleError("binding_isolation_conflict") from None
        except Exception:
            self._outcome(change, failed, "unknown", planned, "storage")
            raise ConsoleError("binding_storage_failed") from None
        recorded = self._outcome(
            change, "connection.assigned", "success", {**planned, "revision": binding.revision}
        )
        return self._assignment(binding, audit_recorded=recorded and published)

    def unassign(self, request: UnassignConnection, principal: Principal) -> AssignmentView:
        caller = self._caller(principal, request.initiative_id)
        if request.resource_type not in BINDABLE:
            raise ConsoleError("unknown_resource")
        try:
            key = ResourceBindingKey(
                self._environment,
                request.initiative_id,
                request.resource_type,
                request.logical_resource_id,
            )
        except ValueError:
            raise ConsoleError("unknown_resource") from None
        change = self._change(
            caller,
            "resource_binding",
            f"{key.resource_type.value}:{key.logical_resource_id}",
            request.initiative_id,
        )
        planned = {"from_revision": request.expected_revision}
        self._intend(change, "connection.unassignment_requested", planned)
        failed, published = "connection.unassignment_failed", True
        try:
            binding = self._bindings.disable(
                key,
                expected_revision=request.expected_revision,
                correlation_id=change.correlation_id,
            )
        except BindingAuditError:
            binding, published = self._bindings.get(key), False
        except (BindingConflictError, BindingNotFoundError):
            self._outcome(change, failed, "failure", planned, "stale_assignment")
            raise ConsoleError("stale_assignment") from None
        except Exception:
            self._outcome(change, failed, "unknown", planned, "storage")
            raise ConsoleError("binding_storage_failed") from None
        recorded = self._outcome(change, "connection.unassigned", "success", planned)
        return self._assignment(binding, audit_recorded=recorded and published)
