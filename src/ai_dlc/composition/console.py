"""Wire the Epic AIDLC-10 browser-facing services over the existing platform components.

Nothing here creates a store, client or credential. Pass the *same* ``contexts``,
``authorization``, ``registry`` (the initiative registry), memberships, workspace service and audit
trail the rest of the host uses, so the console enforces exactly the policy dispatch enforces.
Anything omitted leaves its operations answering ``503 <service>_not_configured``.
"""

from dataclasses import dataclass

from ai_dlc.application.console.access import AccessService
from ai_dlc.application.console.admin import InitiativeAdmin
from ai_dlc.application.console.approvals import ApprovalConsole
from ai_dlc.application.console.routing import RouteService
from ai_dlc.application.initiative_validation.service import InitiativeValidationService


@dataclass(frozen=True)
class ConsoleServices:
    access: AccessService
    routing: RouteService | None = None
    approval_review: ApprovalConsole | None = None
    administration: InitiativeAdmin | None = None


def build_console_services(
    *,
    contexts,
    authorization,
    initiatives,
    memberships,
    environment: str = "runtime",
    agent_registry=None,
    router=None,
    classifier=None,
    approvals=None,
    approval_repository=None,
    workspaces=None,
    artifacts=None,
    validation: InitiativeValidationService | None = None,
    audit=None,
) -> ConsoleServices:
    """``memberships`` must also implement ``MembershipAdminRepository`` for administration."""
    access = AccessService(contexts, memberships, initiatives, environment=environment)
    return ConsoleServices(
        access=access,
        routing=RouteService(access, router, agent_registry, classifier)
        if router is not None and agent_registry is not None
        else None,
        approval_review=ApprovalConsole(
            access, authorization, approvals, approval_repository, workspaces, artifacts
        )
        if approvals is not None and approval_repository is not None and workspaces is not None
        else None,
        administration=InitiativeAdmin(
            access,
            authorization,
            initiatives,
            validation or InitiativeValidationService(),
            memberships,
            audit,
        )
        if hasattr(memberships, "put_membership")
        else None,
    )
