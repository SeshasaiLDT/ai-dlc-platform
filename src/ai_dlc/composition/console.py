"""Wire the Epic AIDLC-10 browser-facing services over the existing platform components.

Nothing here creates a store, client or credential. Pass the *same* ``contexts``,
``authorization``, ``registry`` (the initiative registry), memberships, workspace service and audit
trail the rest of the host uses, so the console enforces exactly the policy dispatch enforces.
Anything omitted leaves its operations answering ``503 <service>_not_configured``.
"""

from dataclasses import dataclass

from ai_dlc.application.audit.trail import PlatformAuditQueryService
from ai_dlc.application.console.access import AccessService
from ai_dlc.application.console.admin import InitiativeAdmin
from ai_dlc.application.console.approvals import ApprovalConsole
from ai_dlc.application.console.connections import ConnectionAdmin
from ai_dlc.application.console.models import ModelConsole
from ai_dlc.application.console.routing import RouteService
from ai_dlc.application.console.status import DeploymentFacts, PlatformStatusService
from ai_dlc.application.initiative_validation.service import InitiativeValidationService


@dataclass(frozen=True)
class ConsoleServices:
    access: AccessService
    routing: RouteService | None = None
    approval_review: ApprovalConsole | None = None
    administration: InitiativeAdmin | None = None
    connections: ConnectionAdmin | None = None
    status: PlatformStatusService | None = None
    models: ModelConsole | None = None
    platform_audit: PlatformAuditQueryService | None = None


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
    connections=None,
    connection_catalog=None,
    connection_secrets=None,
    bindings=None,
    retrieval=None,
    model_admin=None,
    model_reader=None,
    model_inventory=None,
    audit_store=None,
    connection_checker=None,
    onboarding_store=None,
    deployment_facts: DeploymentFacts | None = None,
) -> ConsoleServices:
    """``memberships`` must also implement ``MembershipAdminRepository`` for administration.

    Connection administration needs a *shared, durable* connection repository and binding
    registry (``connections``, ``bindings``), the provider catalog, ``connection_secrets`` (used
    only to derive secret names: it needs no access to any secret) and a ``connection_checker``
    for live validation, without which tests answer ``validation_unavailable``. Model
    configuration needs ``model_admin`` and
    ``model_reader`` over a shared registry repository. Leaving them out leaves those
    operations answering 503 rather than changing one process's memory.
    """

    def platform_admin(principal) -> bool:
        from ai_dlc.application.authorization.decisions import PlatformAuthorizationRequest

        try:
            return authorization.evaluate(PlatformAuthorizationRequest(principal)).allowed
        except Exception:  # noqa: BLE001 - an unanswerable check is a denial
            return False

    access = AccessService(
        contexts, memberships, initiatives, environment=environment, platform_admin=platform_admin
    )
    connection_admin = (
        ConnectionAdmin(
            access,
            authorization,
            initiatives,
            connections,
            connection_catalog,
            connection_secrets,
            bindings,
            audit,
            environment=environment,
            retrieval=retrieval,
            checker=connection_checker,
        )
        if None not in (connections, connection_catalog, connection_secrets, bindings)
        else None
    )
    return ConsoleServices(
        access=access,
        connections=connection_admin,
        status=PlatformStatusService(connection_admin, deployment_facts or DeploymentFacts())
        if connection_admin is not None
        else None,
        models=ModelConsole(connection_admin, model_admin, model_reader, model_inventory, audit)
        if connection_admin is not None and model_admin is not None and model_reader is not None
        else None,
        platform_audit=PlatformAuditQueryService(platform_admin, audit_store)
        if audit_store is not None
        else None,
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
            onboarding_store,
        )
        if hasattr(memberships, "put_membership")
        else None,
    )
