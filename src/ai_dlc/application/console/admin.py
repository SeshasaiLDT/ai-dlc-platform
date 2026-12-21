"""Initiative administration (AIDLC-82): configuration and memberships.

* Reading, validating and activating configuration reuse ``InitiativeRegistry`` (revisions, the
  atomic append) and ``InitiativeValidationService``. Activation validates again on the server, so
  a client that skipped validation cannot activate an invalid profile.
* ``expected_revision`` and a member's ``etag`` are enforced by the conditional write itself, so a
  competing change is a conflict, never an overwrite.
* A profile holds only logical settings (repository, tool, model, policy). Provider credentials and
  physical resources live in Resource Bindings and secrets, which no operation here can read.
* The audit trail is a separate store, so a change and its events are not atomic. Each change
  writes, under one correlation ID:

  1. ``..._requested`` (result ``unknown``) before the write. If it cannot be written, nothing
     changes and retrying is safe.
  2. after the write, either the success event (only for a committed change) or ``..._failed``
     (``failure`` for a conflict, ``unknown`` when the store's outcome is not known).

  If step 2 fails after a commit, the response still succeeds with ``audit_recorded: false``: the
  change must not look safe to repeat. The unmatched ``..._requested`` event is the trace to
  reconcile, and ``AuditTrail.failures`` counts it.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from pydantic import Field, ValidationError

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.audit.models import Actor
from ai_dlc.application.audit.trail import AuditError
from ai_dlc.application.authorization import (
    AdminAction,
    AuthorizationDeniedError,
    AuthorizationRequest,
)
from ai_dlc.application.authorization.ports import (
    MembershipVersionConflictError,
    VersionedMembership,
)
from ai_dlc.application.initiative_validation.models import ValidationSeverity
from ai_dlc.application.initiatives.errors import (
    InitiativeAlreadyExistsError,
    InitiativeEventDeliveryError,
    InitiativeNotFoundError,
    InitiativeRevisionConflictError,
)
from ai_dlc.application.initiatives.models import InitiativeStatus
from ai_dlc.application.planning.models import Identifier
from ai_dlc.domain.identity import (
    AdminPermission,
    InitiativeMembership,
    Principal,
    Role,
)
from ai_dlc.domain.initiative import InitiativeProfile

from .access import AccessService
from .errors import ConsoleError

ASSIGNABLE_ROLES = frozenset(Role) - {Role.PLATFORM_ADMIN}


class InitiativeRef(ContractModel):
    initiative_id: Identifier


class ProfileChange(InitiativeRef):
    profile: dict = Field(max_length=64)


class OnboardInitiative(ProfileChange):
    """A new initiative and its first administrator. Platform administrators only."""

    administrator_id: str = Field(min_length=1, max_length=256, pattern=r"^\S+$")
    # Validate and report findings without creating anything.
    dry_run: bool = False


class ActivateConfiguration(ProfileChange):
    expected_revision: int = Field(ge=1, strict=True)


class DeleteInitiative(InitiativeRef):
    expected_revision: int = Field(ge=1, strict=True)
    confirmation: Identifier


class ManagedInitiative(ContractModel):
    initiative_id: str
    name: str
    description: str | None = None
    status: str
    revision: int


class ManagedInitiatives(ContractModel):
    items: tuple[ManagedInitiative, ...]


class Finding(ContractModel):
    severity: str
    code: str
    path: str | None
    message: str
    validator: str


class ValidationResult(ContractModel):
    initiative_id: str
    valid: bool
    findings: tuple[Finding, ...]
    current_revision: int


class ConfigurationView(ContractModel):
    initiative_id: str
    status: str
    revision: int
    profile: dict
    # Set on activation only. False: committed, but the audit outcome could not be recorded.
    audit_recorded: bool | None = None


class OnboardingResult(ContractModel):
    initiative_id: str
    valid: bool
    findings: tuple[Finding, ...]
    # False for a dry run and for a profile with errors: nothing was created.
    created: bool
    revision: int | None = None
    administrator_id: str | None = None
    audit_recorded: bool | None = None


class RevisionView(ContractModel):
    revision: int
    reason: str
    created_at: str
    source_revision: int | None


class RevisionList(ContractModel):
    current_revision: int
    items: tuple[RevisionView, ...]


class RepositoryOption(ContractModel):
    id: str
    name: str
    access: str


class InitiativeOptions(ContractModel):
    """Logical choices every member needs to fill in an action; no settings, no credentials."""

    initiative_id: str
    name: str
    repositories: tuple[RepositoryOption, ...]
    jira_projects: tuple[str, ...]
    artifact_stores: tuple[str, ...]
    workflows: tuple[str, ...]
    capabilities: tuple[str, ...]


class MemberView(ContractModel):
    principal_id: str
    roles: tuple[str, ...]
    enabled: bool
    # Opaque version of this member's record; send it back to change it.
    etag: str
    # Set on change only. False: committed, but the audit outcome could not be recorded.
    audit_recorded: bool | None = None


class MemberList(ContractModel):
    items: tuple[MemberView, ...]


class SetMembership(InitiativeRef):
    principal_id: str = Field(min_length=1, max_length=256)
    roles: tuple[str, ...] = Field(max_length=6)
    enabled: bool = True
    # None creates a member; otherwise it must match what the administrator saw.
    expected_etag: str | None = None


def etag_of(record: VersionedMembership | None) -> str:
    return "absent" if record is None else f"v{record.version}"


def member_view(record: VersionedMembership, *, audit_recorded: bool | None = None) -> MemberView:
    membership = record.membership
    return MemberView(
        principal_id=membership.principal_id,
        roles=tuple(sorted(r.value for r in membership.roles)),
        enabled=membership.enabled,
        etag=etag_of(record),
        audit_recorded=audit_recorded,
    )


@dataclass(frozen=True)
class _Change:
    """One administrative change, tying its audit events together."""

    principal: Principal
    initiative_id: str | None
    initiative_revision: int
    target_type: str
    target_id: str
    correlation_id: str


class InitiativeAdmin:
    def __init__(
        self,
        access: AccessService,
        authorization,
        registry,
        validation,
        memberships,
        audit=None,
        onboarding=None,
    ):
        # ``onboarding``: a store whose ``create(initiative, revision, membership)`` commits
        # all three or nothing. Without one, onboarding answers ``onboarding_not_configured``.
        self._onboarding = onboarding
        self._access, self._authorization = access, authorization
        self._registry, self._validation = registry, validation
        self._memberships, self._audit = memberships, audit

    # -- authorization and audit ------------------------------------------------------------

    def _require(self, principal: Principal, initiative_id: str, permission: AdminPermission):
        trusted = self._access.trusted(principal, initiative_id)
        try:
            self._authorization.require(
                AuthorizationRequest(
                    principal=principal,
                    initiative_id=initiative_id,
                    action=AdminAction(permission),
                ),
                profile=trusted.resolution.profile,
                initiative_revision=trusted.initiative_revision,
            )
        except AuthorizationDeniedError:
            raise ConsoleError("authorization_failed") from None
        return trusted

    def _change(self, principal, trusted, target_type: str, target_id: str) -> _Change:
        return _Change(
            principal=principal,
            initiative_id=trusted.resolution.authorization.initiative_id,
            initiative_revision=trusted.initiative_revision,
            target_type=target_type,
            target_id=target_id,
            correlation_id=uuid4().hex,
        )

    def _event(self, change: _Change, action: str, result: str, details, reason_code=None):
        return self._audit.event(
            actor=Actor.user(change.principal),
            action=action,
            target_type=change.target_type,
            target_id=change.target_id,
            initiative_id=change.initiative_id,
            result=result,
            reason_code=reason_code,
            correlation_id=change.correlation_id,
            initiative_revision=change.initiative_revision,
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
        """After the write was tried. Never raises for a trail failure."""
        return self._audit.try_record(self._event(change, action, result, details, reason_code))

    # -- onboarding -------------------------------------------------------------------------

    def onboard(self, request: OnboardInitiative, principal: Principal) -> OnboardingResult:
        """Create an initiative and name its first administrator, as one write.

        The only way an initiative comes to exist after deployment, and the only membership a
        platform administrator writes: from then on the initiative's own administrator manages
        its configuration and members.

        The initiative and the administrator's membership commit together or not at all, so
        there is never an initiative waiting for an administrator, and of two concurrent
        requests exactly one succeeds. Repeating a request that already succeeded (after a
        lost response, say) succeeds again without writing; a request that differs in any way
        from what is stored, including the administrator, is refused with
        ``initiative_exists`` and changes nothing.
        """
        if not self._access.is_platform_admin(principal):
            raise ConsoleError("authorization_failed")
        initiative_id, administrator = request.initiative_id, request.administrator_id
        findings, profile = self._findings(request)
        valid = profile is not None and not any(f.severity == "error" for f in findings)
        result = OnboardingResult(
            initiative_id=initiative_id, valid=valid, findings=findings, created=False
        )
        if request.dry_run or not valid:
            return result
        if self._onboarding is None:
            raise ConsoleError("onboarding_not_configured")
        membership = InitiativeMembership(administrator, initiative_id, (Role.INITIATIVE_ADMIN,))
        done = {"created": True, "revision": 1, "administrator_id": administrator}
        if self._audit is None:
            raise ConsoleError("audit_unavailable")
        correlation = uuid4().hex

        def event(action, outcome, reason_code=None):
            return self._audit.event(
                actor=Actor.user(principal),
                action=action,
                target_type="initiative",
                target_id=initiative_id,
                initiative_id=None,  # the platform's trail: the initiative has no readers yet
                result=outcome,
                reason_code=reason_code,
                correlation_id=correlation,
                details={"administrator_id": administrator},
            )

        try:
            if self._already_onboarded(profile, membership):
                return result.model_copy(update={**done, "audit_recorded": True})
        except ConsoleError as refused:
            if refused.code == "initiative_exists":
                # An attempt to onboard over an existing initiative is worth a record.
                self._audit.try_record(
                    event("initiative.onboarding_failed", "failure", "initiative_exists")
                )
            raise
        try:
            self._audit.record(event("initiative.onboarding_requested", "unknown"))
        except AuditError:
            raise ConsoleError("audit_unavailable") from None
        failed = "initiative.onboarding_failed"
        try:
            self._registry.create(
                profile,
                insert=lambda registered, revision: self._onboarding.create(
                    registered, revision, membership
                ),
            )
        except InitiativeEventDeliveryError:
            pass  # committed; only the registry's own event was not delivered
        except InitiativeAlreadyExistsError:
            # Possibly our own earlier attempt whose answer was lost, or a concurrent twin.
            if self._already_onboarded(profile, membership):
                recorded = self._audit.try_record(event("initiative.onboarded", "success"))
                return result.model_copy(update={**done, "audit_recorded": recorded})
            self._audit.try_record(event(failed, "failure", "initiative_exists"))
            raise ConsoleError("initiative_exists") from None
        except Exception:
            # All or nothing: either nothing was written, or (outcome unknown) everything
            # was and repeating the request will say so.
            self._audit.try_record(event(failed, "unknown", "configuration_storage_failed"))
            raise ConsoleError("configuration_storage_failed") from None
        recorded = self._audit.try_record(event("initiative.onboarded", "success"))
        return result.model_copy(update={**done, "audit_recorded": recorded})

    def _already_onboarded(self, profile, membership: InitiativeMembership) -> bool:
        """Exactly this onboarding is what is stored: same profile, still at its first
        revision, and this administrator, enabled, as the initiative's administrator."""
        initiative_id = membership.initiative_id
        try:
            existing = self._registry.get(initiative_id)
        except InitiativeNotFoundError:
            return False
        except Exception:
            raise ConsoleError("configuration_storage_failed") from None
        try:
            stored = self._memberships.find_membership(membership.principal_id, initiative_id)
        except Exception:
            raise ConsoleError("membership_storage_failed") from None
        if (
            existing.status is not InitiativeStatus.ACTIVE
            or existing.current_revision != 1
            or existing.profile != profile
            or stored is None
        ):
            raise ConsoleError("initiative_exists")
        found = stored.membership
        if not found.enabled or Role.INITIATIVE_ADMIN not in found.roles:
            raise ConsoleError("initiative_exists")
        return True

    # -- platform initiative lifecycle -------------------------------------------------------

    def _require_platform(self, principal: Principal) -> None:
        if not self._access.is_platform_admin(principal):
            raise ConsoleError("authorization_failed")

    def _platform_record(self, principal: Principal, initiative_id: str):
        self._require_platform(principal)
        try:
            return self._registry.get(initiative_id)
        except InitiativeNotFoundError:
            raise ConsoleError("initiative_not_found") from None
        except Exception:
            raise ConsoleError("configuration_storage_failed") from None

    def platform_list(self, request, principal: Principal) -> ManagedInitiatives:
        self._require_platform(principal)
        try:
            records = self._registry.list()
        except Exception:
            raise ConsoleError("configuration_storage_failed") from None
        return ManagedInitiatives(
            items=tuple(
                ManagedInitiative(
                    initiative_id=record.id,
                    name=record.profile.initiative.name,
                    description=record.profile.initiative.description,
                    status=record.status.value,
                    revision=record.current_revision,
                )
                for record in records
            )
        )

    def _configuration(self, record, *, audit_recorded=None) -> ConfigurationView:
        return ConfigurationView(
            initiative_id=record.id,
            status=record.status.value,
            revision=record.current_revision,
            profile=record.profile.model_dump(mode="json"),
            audit_recorded=audit_recorded,
        )

    def platform_get(self, request: InitiativeRef, principal: Principal) -> ConfigurationView:
        return self._configuration(self._platform_record(principal, request.initiative_id))

    def _platform_change(self, principal: Principal, record) -> _Change:
        # Global administration is audited in the platform trail; the caller need not be a member.
        return _Change(
            principal, None, record.current_revision, "initiative", record.id, uuid4().hex
        )

    def platform_validate(self, request: ProfileChange, principal: Principal) -> ValidationResult:
        current = self._platform_record(principal, request.initiative_id)
        if current.status is not InitiativeStatus.ACTIVE:
            raise ConsoleError("initiative_disabled")
        return self._validate(request, current.current_revision)

    def platform_activate(
        self, request: ActivateConfiguration, principal: Principal
    ) -> ConfigurationView:
        current = self._platform_record(principal, request.initiative_id)
        if current.status is not InitiativeStatus.ACTIVE:
            raise ConsoleError("initiative_disabled")
        return self._activate(request, current, self._platform_change(principal, current))

    def platform_delete(self, request: DeleteInitiative, principal: Principal) -> ConfigurationView:
        """Logical deletion disables all new initiative access and retains the audit trail."""
        current = self._platform_record(principal, request.initiative_id)
        if request.confirmation != request.initiative_id:
            raise ConsoleError("invalid_confirmation")
        if current.current_revision != request.expected_revision:
            raise ConsoleError("stale_revision")
        if current.status is InitiativeStatus.DISABLED:
            return self._configuration(current)
        change = self._platform_change(principal, current)
        details = {"revision": current.current_revision, "status": "disabled"}
        self._intend(change, "initiative.deletion_requested", details)
        failed = "initiative.deletion_failed"
        published = True
        try:
            disabled = self._registry.disable(
                current.id, expected_revision=request.expected_revision
            )
        except InitiativeEventDeliveryError as error:
            disabled, published = error.committed, False
        except InitiativeRevisionConflictError:
            self._outcome(change, failed, "failure", details, "stale_revision")
            raise ConsoleError("stale_revision") from None
        except Exception:
            self._outcome(change, failed, "unknown", details, "configuration_storage_failed")
            raise ConsoleError("configuration_storage_failed") from None
        recorded = self._outcome(change, "initiative.deleted", "success", details)
        return self._configuration(disabled, audit_recorded=recorded and published)

    # -- configuration ----------------------------------------------------------------------

    def options(self, request: InitiativeRef, principal: Principal) -> InitiativeOptions:
        trusted = self._access.trusted(principal, request.initiative_id)
        profile = trusted.resolution.profile
        git = profile.integrations.git
        return InitiativeOptions(
            initiative_id=request.initiative_id,
            name=profile.initiative.name,
            repositories=tuple(
                RepositoryOption(id=r.id, name=r.name, access=r.access.value)
                for r in (git.repositories if git.enabled else ())
            ),
            jira_projects=tuple(
                profile.integrations.jira.projects if profile.integrations.jira.enabled else ()
            ),
            artifact_stores=tuple(store.id for store in profile.artifacts.stores),
            workflows=tuple(w.id for w in profile.routing.workflows if w.enabled),
            capabilities=tuple(
                sorted(c.value for c in trusted.resolution.authorization.capabilities)
            ),
        )

    def get(self, request: InitiativeRef, principal: Principal) -> ConfigurationView:
        self._require(principal, request.initiative_id, AdminPermission.INITIATIVE_POLICY_MANAGE)
        registered = self._registry.get(request.initiative_id)
        return self._configuration(registered)

    def validate(self, request: ProfileChange, principal: Principal) -> ValidationResult:
        self._require(principal, request.initiative_id, AdminPermission.INITIATIVE_POLICY_MANAGE)
        current = self._registry.get(request.initiative_id).current_revision
        return self._validate(request, current)

    def _validate(self, request: ProfileChange, current: int) -> ValidationResult:
        findings, _ = self._findings(request)
        return ValidationResult(
            initiative_id=request.initiative_id,
            valid=not any(f.severity == "error" for f in findings),
            findings=findings,
            current_revision=current,
        )

    def _findings(self, request: ProfileChange):
        try:
            profile = InitiativeProfile.model_validate(request.profile)
        except ValidationError as error:
            # Field paths and messages only; never the submitted values.
            return (
                tuple(
                    Finding(
                        severity="error",
                        code="invalid_profile",
                        path=".".join(str(part) for part in item["loc"]) or None,
                        message=str(item["msg"])[:200],
                        validator="schema",
                    )
                    for item in error.errors()[:50]
                ),
                None,
            )
        if profile.initiative.id != request.initiative_id:
            return (
                (
                    Finding(
                        severity="error",
                        code="initiative_mismatch",
                        path="initiative.id",
                        message="The profile belongs to a different initiative.",
                        validator="schema",
                    ),
                ),
                None,
            )
        report = self._validation.validate(profile)
        return (
            tuple(
                Finding(
                    severity=f.severity.value,
                    code=f.code,
                    path=f.path,
                    message=f.message,
                    validator=f.validator,
                )
                for f in report.findings
            ),
            profile,
        )

    def activate(self, request: ActivateConfiguration, principal: Principal) -> ConfigurationView:
        trusted = self._require(
            principal, request.initiative_id, AdminPermission.INITIATIVE_POLICY_MANAGE
        )
        current = self._registry.get(request.initiative_id)
        return self._activate(
            request, current, self._change(principal, trusted, "initiative", request.initiative_id)
        )

    def _activate(
        self, request: ActivateConfiguration, current, change: _Change
    ) -> ConfigurationView:
        if current.status is not InitiativeStatus.ACTIVE:
            raise ConsoleError("initiative_disabled")
        if current.current_revision != request.expected_revision:
            raise ConsoleError("stale_revision")
        findings, profile = self._findings(request)
        if profile is None or any(f.severity == ValidationSeverity.ERROR.value for f in findings):
            raise ConsoleError("validation_failed")
        expected = request.expected_revision
        planned = {"from_revision": expected, "to_revision": expected + 1}
        self._intend(change, "initiative.configuration_activation_requested", planned)
        failed = "initiative.configuration_activation_failed"
        published = True
        try:
            updated = self._registry.update(
                request.initiative_id, profile, expected_revision=expected, require_active=True
            )
        except InitiativeEventDeliveryError as error:
            updated, published = error.committed, False
        except InitiativeRevisionConflictError:
            self._outcome(change, failed, "failure", planned, "stale_revision")
            raise ConsoleError("stale_revision") from None
        except Exception:
            self._outcome(change, failed, "unknown", planned, "configuration_storage_failed")
            raise ConsoleError("configuration_storage_failed") from None
        recorded = self._outcome(
            change,
            "initiative.configuration_activated",
            "success",
            {
                "from_revision": updated.current_revision - 1,
                "to_revision": updated.current_revision,
            },
        )
        return self._configuration(updated, audit_recorded=recorded and published)

    def revisions(self, request: InitiativeRef, principal: Principal) -> RevisionList:
        self._require(principal, request.initiative_id, AdminPermission.INITIATIVE_POLICY_MANAGE)
        current = self._registry.get(request.initiative_id).current_revision
        items = self._registry.list_revisions(request.initiative_id)
        return RevisionList(
            current_revision=current,
            items=tuple(
                RevisionView(
                    revision=item.revision,
                    reason=item.reason.value,
                    created_at=item.created_at.isoformat(),
                    source_revision=item.source_revision,
                )
                for item in reversed(items)
            ),
        )

    # -- memberships ------------------------------------------------------------------------

    def members(self, request: InitiativeRef, principal: Principal) -> MemberList:
        self._require(
            principal, request.initiative_id, AdminPermission.INITIATIVE_MEMBERSHIP_MANAGE
        )
        return MemberList(
            items=tuple(
                member_view(record)
                for record in self._memberships.list_initiative_memberships(request.initiative_id)
            )
        )

    def set_member(self, request: SetMembership, principal: Principal) -> MemberView:
        trusted = self._require(
            principal, request.initiative_id, AdminPermission.INITIATIVE_MEMBERSHIP_MANAGE
        )
        try:
            roles = tuple(Role(role) for role in request.roles)
        except ValueError:
            raise ConsoleError("invalid_role") from None
        if not set(roles) <= ASSIGNABLE_ROLES:
            raise ConsoleError("invalid_role")
        # An administrator cannot lock themselves out or change their own grants.
        if request.principal_id == principal.subject_id:
            raise ConsoleError("cannot_modify_self")
        existing = self._memberships.find_membership(request.principal_id, request.initiative_id)
        if etag_of(existing) != (request.expected_etag or "absent"):
            raise ConsoleError("stale_membership")
        updated = InitiativeMembership(
            request.principal_id, request.initiative_id, roles, request.enabled
        )
        change = self._change(principal, trusted, "membership", request.principal_id)
        details = {
            "roles": sorted(r.value for r in updated.roles),
            "enabled": request.enabled,
            "created": existing is None,
        }
        self._intend(change, "initiative.membership_change_requested", details)
        failed = "initiative.membership_change_failed"
        try:
            saved = self._memberships.put_membership(
                updated, expected_version=None if existing is None else existing.version
            )
        except MembershipVersionConflictError:
            self._outcome(change, failed, "failure", details, "stale_membership")
            raise ConsoleError("stale_membership") from None
        except Exception:
            self._outcome(change, failed, "unknown", details, "membership_storage_failed")
            raise ConsoleError("membership_storage_failed") from None
        recorded = self._outcome(change, "initiative.membership_changed", "success", details)
        return member_view(saved, audit_recorded=recorded)
