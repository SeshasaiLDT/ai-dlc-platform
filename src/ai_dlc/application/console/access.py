"""Who the caller is and what they may do (AIDLC-77/78).

The answer is derived from current membership and the role policy on every call; nothing is cached
for the browser to trust. The browser may use it to decide what to *show*; the server still
authorizes every operation.
"""

from __future__ import annotations

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection
from ai_dlc.application.initiatives.models import InitiativeStatus
from ai_dlc.application.planning.models import Identifier
from ai_dlc.domain.identity import AdminPermission, Principal

from .errors import ConsoleError


class ListInitiatives(ContractModel):
    pass


class InitiativeSummary(ContractModel):
    initiative_id: str
    name: str
    description: str | None = None
    revision: int
    roles: tuple[str, ...]


class InitiativeDirectory(ContractModel):
    items: tuple[InitiativeSummary, ...]


class AccessRequest(ContractModel):
    initiative_id: Identifier


class AccessView(ContractModel):
    initiative_id: str
    initiative_name: str
    initiative_revision: int
    roles: tuple[str, ...]
    capabilities: tuple[str, ...]
    tool_permissions: tuple[str, ...]
    admin_permissions: tuple[str, ...]
    can_create_workspace: bool
    can_decide_approvals: bool
    can_manage_configuration: bool
    can_manage_memberships: bool
    # Connections and model configuration: the initiative's administrator, or the platform's.
    can_manage_connections: bool = False
    platform_admin: bool = False


class PlatformAccessRequest(ContractModel):
    pass


class PlatformAccessView(ContractModel):
    platform_admin: bool


class AccessService:
    def __init__(
        self,
        contexts,
        memberships,
        registry,
        *,
        environment: str = "runtime",
        platform_admin=None,
    ):
        self._contexts, self._memberships = contexts, memberships
        self._registry, self._environment = registry, environment
        # principal -> bool, answered by the authorization service. None: nobody is one.
        self._platform_admin = platform_admin

    def is_platform_admin(self, principal: Principal) -> bool:
        return self._is_platform_admin(principal)

    def _is_platform_admin(self, principal: Principal) -> bool:
        return self._platform_admin is not None and self._platform_admin(principal) is True

    def platform(self, request: PlatformAccessRequest, principal: Principal) -> PlatformAccessView:
        if not isinstance(principal, Principal):
            raise ConsoleError("authorization_failed")
        return PlatformAccessView(platform_admin=self._is_platform_admin(principal))

    def trusted(self, principal: Principal, initiative_id: str):
        """Active initiative and enabled membership, resolved now."""
        if not isinstance(principal, Principal):
            raise ConsoleError("authorization_failed")
        try:
            return self._contexts.resolve(
                AuthenticatedRuntimeSelection(
                    principal, initiative_id, self._environment, f"console-{initiative_id}"
                )
            )
        except Exception:
            raise ConsoleError("authorization_failed") from None

    def list(self, request: ListInitiatives, principal: Principal) -> InitiativeDirectory:
        """Only initiatives the caller currently belongs to, enabled and active."""
        if not isinstance(principal, Principal):
            raise ConsoleError("authorization_failed")
        items = []
        for membership in self._memberships.list_memberships(principal.subject_id):
            if not membership.enabled:
                continue
            try:
                registered = self._registry.get(membership.initiative_id)
            except Exception:
                continue
            if registered.status is not InitiativeStatus.ACTIVE:
                continue
            items.append(
                InitiativeSummary(
                    initiative_id=registered.id,
                    name=registered.profile.initiative.name,
                    description=registered.profile.initiative.description,
                    revision=registered.current_revision,
                    roles=tuple(sorted(role.value for role in membership.roles)),
                )
            )
        return InitiativeDirectory(items=tuple(sorted(items, key=lambda i: i.initiative_id)))

    def get(self, request: AccessRequest, principal: Principal) -> AccessView:
        trusted = self.trusted(principal, request.initiative_id)
        resolved = trusted.resolution.authorization
        admin = resolved.admin_permissions
        platform_admin = self._is_platform_admin(principal)
        return AccessView(
            initiative_id=request.initiative_id,
            initiative_name=trusted.resolution.profile.initiative.name,
            initiative_revision=trusted.initiative_revision,
            roles=tuple(sorted(role.value for role in resolved.membership.roles)),
            capabilities=tuple(sorted(c.value for c in resolved.capabilities)),
            tool_permissions=tuple(sorted(p.value for p in resolved.tool_permissions)),
            admin_permissions=tuple(sorted(p.value for p in admin)),
            can_create_workspace=resolved.can_create_workspace,
            can_decide_approvals=AdminPermission.INITIATIVE_APPROVAL_MANAGE in admin,
            can_manage_configuration=AdminPermission.INITIATIVE_POLICY_MANAGE in admin,
            can_manage_memberships=AdminPermission.INITIATIVE_MEMBERSHIP_MANAGE in admin,
            can_manage_connections=platform_admin
            or AdminPermission.INITIATIVE_POLICY_MANAGE in admin,
            platform_admin=platform_admin,
        )


__all__ = [
    "AccessRequest",
    "AccessService",
    "AccessView",
    "InitiativeDirectory",
    "InitiativeSummary",
    "ListInitiatives",
    "PlatformAccessRequest",
    "PlatformAccessView",
]
