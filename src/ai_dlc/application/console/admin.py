"""Initiative administration (AIDLC-82): configuration and memberships.

* Reading, validating and activating configuration reuse ``InitiativeRegistry`` (revisions, the
  atomic append) and ``InitiativeValidationService``. Activation validates again on the server, so
  a client that skipped validation cannot activate an invalid profile. ``expected_revision`` makes
  a change made since the administrator last looked a conflict, never an overwrite.
* A profile holds only logical settings (repository, tool, model, policy). Provider credentials and
  physical resources live in Resource Bindings and secrets, which no operation here can read.
* Every state change records an audit event *before* it is applied, so an unavailable audit trail
  stops the change.
"""

from __future__ import annotations

import hashlib
import json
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
from ai_dlc.application.initiative_validation.models import ValidationSeverity
from ai_dlc.application.initiatives.errors import InitiativeRegistryError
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


class ActivateConfiguration(ProfileChange):
    expected_revision: int = Field(ge=1, strict=True)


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


class MemberList(ContractModel):
    items: tuple[MemberView, ...]


class SetMembership(InitiativeRef):
    principal_id: str = Field(min_length=1, max_length=256)
    roles: tuple[str, ...] = Field(max_length=6)
    enabled: bool = True
    # None creates a member; otherwise it must match what the administrator saw.
    expected_etag: str | None = None


def etag_of(membership: InitiativeMembership | None) -> str:
    if membership is None:
        return "absent"
    data = json.dumps([sorted(r.value for r in membership.roles), membership.enabled])
    return hashlib.sha256(data.encode()).hexdigest()[:16]


class InitiativeAdmin:
    def __init__(
        self,
        access: AccessService,
        authorization,
        registry,
        validation,
        memberships,
        audit=None,
    ):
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

    def _record(self, principal, trusted, action, target_type, target_id, details) -> None:
        if self._audit is None:
            raise ConsoleError("audit_unavailable")
        try:
            self._audit.record(
                self._audit.event(
                    actor=Actor.user(principal),
                    action=action,
                    target_type=target_type,
                    target_id=target_id,
                    initiative_id=trusted.resolution.authorization.initiative_id,
                    result="success",
                    correlation_id=uuid4().hex,
                    initiative_revision=trusted.initiative_revision,
                    details=details,
                )
            )
        except AuditError:
            raise ConsoleError("audit_unavailable") from None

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
        return ConfigurationView(
            initiative_id=request.initiative_id,
            status=registered.status.value,
            revision=registered.current_revision,
            profile=registered.profile.model_dump(mode="json"),
        )

    def validate(self, request: ProfileChange, principal: Principal) -> ValidationResult:
        self._require(principal, request.initiative_id, AdminPermission.INITIATIVE_POLICY_MANAGE)
        current = self._registry.get(request.initiative_id).current_revision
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
        if current.current_revision != request.expected_revision:
            raise ConsoleError("stale_revision")
        findings, profile = self._findings(request)
        if profile is None or any(f.severity == ValidationSeverity.ERROR.value for f in findings):
            raise ConsoleError("validation_failed")
        self._record(
            principal,
            trusted,
            "initiative.configuration_activated",
            "initiative",
            request.initiative_id,
            {
                "from_revision": current.current_revision,
                "to_revision": current.current_revision + 1,
            },
        )
        try:
            updated = self._registry.update(request.initiative_id, profile)
        except InitiativeRegistryError:
            raise ConsoleError("stale_revision") from None
        return ConfigurationView(
            initiative_id=request.initiative_id,
            status=updated.status.value,
            revision=updated.current_revision,
            profile=updated.profile.model_dump(mode="json"),
        )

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
                MemberView(
                    principal_id=m.principal_id,
                    roles=tuple(sorted(r.value for r in m.roles)),
                    enabled=m.enabled,
                    etag=etag_of(m),
                )
                for m in self._memberships.list_initiative_memberships(request.initiative_id)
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
        self._record(
            principal,
            trusted,
            "initiative.membership_changed",
            "membership",
            request.principal_id,
            {
                "roles": sorted(r.value for r in roles),
                "enabled": request.enabled,
                "created": existing is None,
            },
        )
        self._memberships.put_membership(updated)
        return MemberView(
            principal_id=updated.principal_id,
            roles=tuple(sorted(r.value for r in updated.roles)),
            enabled=updated.enabled,
            etag=etag_of(updated),
        )
