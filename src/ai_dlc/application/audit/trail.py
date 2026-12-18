"""The append-only audit trail, its authorized reader, and bridges from existing sinks.

There is deliberately no update, delete or "amend" anywhere in this package.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Protocol

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.authorization import AdminAction, AuthorizationRequest
from ai_dlc.application.observability.transitions import step_transitions
from ai_dlc.application.planning.models import Identifier
from ai_dlc.application.workspace.models import Page, new_sortable_id
from ai_dlc.application.workspace.ports import WorkspaceError
from ai_dlc.application.workspace.service import Cursor, Limit
from ai_dlc.domain.identity import AdminPermission

from .models import Actor, AuditEvent, RedactionPolicy


class AuditError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class AuditStore(Protocol):
    """Create-only. A store offers no way to change or remove an event."""

    def append(self, event: AuditEvent) -> None:
        """Raise on any failure, including an event ID that already exists."""

    def list_day(
        self, initiative_id: str | None, day: date, *, limit: int, cursor: str | None
    ) -> Page[AuditEvent]: ...

    def list_target(
        self,
        initiative_id: str | None,
        target_type: str,
        target_id: str,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page[AuditEvent]: ...


class AuditTrail:
    def __init__(
        self,
        store: AuditStore,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        id_factory: Callable[[datetime], str] = new_sortable_id,
        policy: RedactionPolicy | None = None,
    ):
        self.store, self.clock, self.id_factory = store, clock, id_factory
        self.policy = policy or RedactionPolicy()
        self.failures = 0

    def event(self, *, actor: Actor, occurred_at: datetime | None = None, details=None, **fields):
        """Build an event. Details pass through the redaction policy here, and only here."""
        at = (occurred_at or self.clock()).astimezone(UTC)
        return AuditEvent(
            event_id=self.id_factory(at),
            occurred_at=at,
            actor=actor,
            details=self.policy.redact(details),
            **fields,
        )

    def record(self, event: AuditEvent) -> AuditEvent:
        """Append or raise `audit_unavailable`. Callers guarding an action must not proceed."""
        try:
            self.store.append(event)
        except Exception:
            self.failures += 1
            raise AuditError("audit_unavailable") from None
        return event

    def try_record(self, event: AuditEvent) -> bool:
        """For events about something already refused or already committed elsewhere."""
        try:
            self.record(event)
        except AuditError:
            return False
        return True


# -- authorized reading ---------------------------------------------------------------------


class ListAuditEvents(ContractModel):
    initiative_id: Identifier
    day: date | None = None
    target_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,47}$")
    target_id: str | None = Field(default=None, min_length=1, max_length=256)
    limit: int = Limit
    cursor: str | None = Cursor

    @model_validator(mode="after")
    def one_selector(self):
        if (self.target_type is None) != (self.target_id is None):
            raise ValueError("target_type and target_id go together")
        if self.target_type is not None and self.day is not None:
            raise ValueError("select by day or by target")
        return self


class AuditQueryService:
    """Initiative administrators read their initiative's trail. Nobody edits it."""

    def __init__(self, workspaces, store: AuditStore, *, clock=lambda: datetime.now(UTC)):
        self.workspaces, self.store, self.clock = workspaces, store, clock

    def list(self, request: ListAuditEvents, principal) -> Page[AuditEvent]:
        request = ListAuditEvents.model_validate(request.model_dump())
        trusted = self.workspaces.trusted(principal, request.initiative_id)
        try:
            self.workspaces.authorization.require(
                AuthorizationRequest(
                    principal,
                    request.initiative_id,
                    AdminAction(AdminPermission.INITIATIVE_POLICY_MANAGE),
                ),
                profile=trusted.resolution.profile,
                initiative_revision=trusted.initiative_revision,
            )
        except Exception:
            raise WorkspaceError("authorization_failed") from None
        try:
            if request.target_type is not None:
                return self.store.list_target(
                    request.initiative_id,
                    request.target_type,
                    request.target_id,
                    limit=request.limit,
                    cursor=request.cursor,
                )
            return self.store.list_day(
                request.initiative_id,
                request.day or self.clock().astimezone(UTC).date(),
                limit=request.limit,
                cursor=request.cursor,
            )
        except WorkspaceError:
            raise
        except Exception:
            raise WorkspaceError("audit_storage_failed") from None


class ListPlatformAuditEvents(ContractModel):
    """Platform-scoped events: connection and model configuration."""

    day: date | None = None
    target_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,47}$")
    target_id: str | None = Field(default=None, min_length=1, max_length=256)
    limit: int = Limit
    cursor: str | None = Cursor

    @model_validator(mode="after")
    def one_selector(self):
        if (self.target_type is None) != (self.target_id is None):
            raise ValueError("target_type and target_id go together")
        if self.target_type is not None and self.day is not None:
            raise ValueError("select by day or by target")
        return self


class PlatformAuditQueryService:
    """Platform administrators read the platform's own trail. Nobody edits it."""

    def __init__(self, is_platform_admin, store: AuditStore, *, clock=lambda: datetime.now(UTC)):
        self._allowed, self.store, self.clock = is_platform_admin, store, clock

    def list(self, request: ListPlatformAuditEvents, principal) -> Page[AuditEvent]:
        request = ListPlatformAuditEvents.model_validate(request.model_dump())
        if self._allowed(principal) is not True:
            raise WorkspaceError("authorization_failed")
        try:
            if request.target_type is not None:
                return self.store.list_target(
                    None,
                    request.target_type,
                    request.target_id,
                    limit=request.limit,
                    cursor=request.cursor,
                )
            return self.store.list_day(
                None,
                request.day or self.clock().astimezone(UTC).date(),
                limit=request.limit,
                cursor=request.cursor,
            )
        except WorkspaceError:
            raise
        except Exception:
            raise WorkspaceError("audit_storage_failed") from None


# -- execution transitions ------------------------------------------------------------------

_ATTEMPT_RESULT = {"succeeded": "success", "failed": "failure", "cancelled": "failure"}


class ExecutionAudit:
    """Audit events for one execution save, committed in the same transaction as the save."""

    def __init__(self, trail: AuditTrail):
        self.trail = trail

    def __call__(self, before, after, *, limit: int | None = None) -> tuple[AuditEvent, ...]:
        owner = Actor(type="user", id=after.principal_id, provider=after.provider)
        common = {
            "initiative_id": after.initiative_id,
            "correlation_id": after.correlation_id,
            "request_id": after.request_id,
            "trace_id": after.trace_id,
            "execution_id": after.execution_id,
            "occurred_at": after.updated_at,
        }
        events = []

        def build(*, details=None, **fields):
            # Events of one save share its timestamp; the committed execution revision
            # orders them against the events of other saves.
            return self.trail.event(
                details={**(details or {}), "revision": after.revision}, **fields
            )

        if before is None:
            return (
                build(
                    actor=owner,
                    action="execution.admitted",
                    target_type="execution",
                    target_id=after.execution_id,
                    result="success",
                    details={"plan_id": after.plan_id, "steps": len(after.steps)},
                    **common,
                ),
            )
        if after.cancel_requested and not before.cancel_requested:
            # Only the owner can request cancellation (RecoveryService.cancel).
            events.append(
                build(
                    actor=owner,
                    action="execution.cancel_requested",
                    target_type="execution",
                    target_id=after.execution_id,
                    result="success",
                    **common,
                )
            )
        for kind, step, attempt in step_transitions(before, after):
            result = step.result
            code = result.error.code if result is not None and result.error else None
            agent_id = attempt.agent_id if attempt is not None else None
            outcome = attempt.outcome if kind != "decided" else step.state
            events.append(
                build(
                    # The agent the platform dispatched to; the platform itself otherwise.
                    actor=Actor.agent(agent_id) if agent_id else Actor.system("recovery"),
                    action=f"step.{'attempt' if kind == 'attempt' else kind}.{outcome}",
                    target_type="step",
                    target_id=step.task_id,
                    result=_ATTEMPT_RESULT.get(outcome, "unknown")
                    if outcome != "blocked"
                    else "failure",
                    reason_code=code,
                    details={
                        "step_id": step.step_id,
                        "attempt": attempt.number if attempt is not None else None,
                        "capability": result.capability.value if result is not None else None,
                        "remote_task_id": attempt.remote_task_id if attempt else None,
                    },
                    **common,
                )
            )
        if after.state != before.state and after.state != "active":
            events.append(
                build(
                    actor=Actor.system("recovery"),
                    action=f"execution.state.{after.state}",
                    target_type="execution",
                    target_id=after.execution_id,
                    result="success"
                    if after.state in {"succeeded", "cancelled"}
                    else "unknown"
                    if after.state == "uncertain"
                    else "failure",
                    details={"from": before.state, "cancellation": after.cancellation},
                    **common,
                )
            )
        if limit is not None and len(events) > limit:
            # The storage transaction has no room for one event per step. Never drop the
            # record silently: keep the execution-level events and summarize the steps.
            steps = [event for event in events if event.target_type == "step"]
            events = [event for event in events if event.target_type != "step"]
            events.append(
                build(
                    actor=Actor.system("recovery"),
                    action="execution.steps.changed",
                    target_type="execution",
                    target_id=after.execution_id,
                    result="unknown",
                    details={
                        "summarized": len(steps),
                        "actions": sorted({event.action for event in steps}),
                    },
                    **common,
                )
            )
        return tuple(events)


# -- bridges from the sinks earlier epics defined -------------------------------------------


def _name(value) -> str:
    raw = getattr(value, "value", value)
    return str(raw).lower().replace(":", "_").replace("-", "_").replace(".", "_")


class AuthorizationAuditBridge:
    """AuthorizationAuditSink. Raises on failure, so authorization stays fail closed."""

    def __init__(self, trail: AuditTrail):
        self.trail = trail

    def record(self, event) -> None:
        action = event.action
        subject = next(
            (
                getattr(action, name)
                for name in ("permission", "capability", "operation")
                if hasattr(action, name)
            ),
            None,
        )
        self.trail.record(
            self.trail.event(
                actor=Actor(type="user", id=event.principal_id),
                action="authorization.decision",
                target_type="initiative" if event.initiative_id else "platform",
                target_id=event.initiative_id or "platform",
                initiative_id=event.initiative_id,
                result="success" if event.allowed else "denied",
                reason_code=_name(event.reason),
                # The decision carries no request correlation; its own ID is the handle.
                correlation_id=event.decision_id,
                initiative_revision=event.initiative_revision,
                occurred_at=event.occurred_at,
                details={
                    "kind": type(action).__name__,
                    "subject": _name(subject) if subject is not None else None,
                    "target_kind": type(event.target).__name__ if event.target else None,
                },
            )
        )


class BindingAuditBridge:
    """BindingEventSink: resource binding (configuration) mutations."""

    def __init__(self, trail: AuditTrail, *, actor: Actor | None = None):
        self.trail, self.actor = trail, actor or Actor.system("resource_bindings")

    def publish(self, event) -> None:
        key = event.key
        self.trail.record(
            self.trail.event(
                actor=self.actor,
                action=f"configuration.binding.{_name(event.event_type)}",
                target_type="resource_binding",
                target_id=f"{key.resource_type.value}:{key.logical_resource_id}",
                initiative_id=key.initiative_id,
                result="success",
                correlation_id=event.correlation_id,
                occurred_at=event.occurred_at,
                # Logical identity only: the binding's physical details are not copied here.
                details={"environment": key.environment, "revision": event.revision},
            )
        )


class RegistryAuditBridge:
    """RegistryEventSink: Initiative Profile (configuration) mutations."""

    def __init__(self, trail: AuditTrail, *, actor: Actor | None = None):
        self.trail, self.actor = trail, actor or Actor.system("initiative_registry")

    def publish(self, event) -> None:
        self.trail.record(
            self.trail.event(
                actor=self.actor,
                action=f"configuration.{_name(event.event_type)}",
                target_type="initiative",
                target_id=event.initiative_id,
                initiative_id=event.initiative_id,
                result="success",
                correlation_id=f"registry.{event.initiative_id}.{event.occurred_at.timestamp()}",
                occurred_at=event.occurred_at,
                details=dict(event.metadata),
            )
        )


class GatewayAuditBridge:
    """GatewayTelemetrySink: every governed tool invocation, allowed or not."""

    _RESULT = {"success": "success", "denied": "denied", "error": "failure"}

    def __init__(self, trail: AuditTrail):
        self.trail = trail

    def record(self, event) -> None:
        if event.action != "invoke":
            return
        self.trail.record(
            self.trail.event(
                actor=Actor(type="user", id=event.principal_id),
                action="tool.invoke",
                target_type="tool",
                target_id=event.tool_name or "unknown",
                initiative_id=event.initiative_id,
                result=self._RESULT.get(event.outcome, "unknown"),
                correlation_id=event.correlation_id,
            )
        )


class AuditingApprovalRepository:
    """ApprovalRepository decorator.

    The approval store already commits its own audit event atomically with each change and
    stays the source of truth. This copies committed changes into the central trail so one
    query covers them. The copy is made after the commit; if it fails the caller gets
    `audit_unavailable` and repeating the (idempotent) call retries it.
    """

    def __init__(self, inner, trail: AuditTrail):
        self._inner, self._trail = inner, trail

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def commit(self, record, event, *, expected_version):
        saved = self._inner.commit(record, event, expected_version=expected_version)
        decided = saved.decided_by is not None
        self._trail.record(
            self._trail.event(
                actor=Actor(type="user", id=saved.decided_by if decided else saved.principal_id),
                action=f"approval.{_name(saved.status)}",
                target_type="approval",
                target_id=saved.approval_id,
                initiative_id=saved.initiative_id,
                result="success",
                correlation_id=saved.approval_id,
                initiative_revision=saved.initiative_revision,
                occurred_at=saved.decided_at or saved.requested_at,
                details={
                    "operation": _name(saved.operation),
                    "tool": _name(saved.tool),
                    "version": saved.version,
                },
            )
        )
        return saved
