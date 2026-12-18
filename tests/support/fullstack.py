"""The whole platform, composed for a browser: the host, console services, the orchestrator with
persisted task flow, and real hosted capability agents reached over A2A.

Real: the ASGI host (`RuntimeApp`), authentication service and bearer handling, initiative
registry and validation, membership and role authorization, tool policy and approvals, audit
trail, workspace/task/artifact services, planning, recovery and the orchestrator, the A2A client
(official SDK) and the capability hosts (`CapabilityHost`: investigation and change impact),
their agent classes, tool policy and governed gateway/knowledge/model services.

Doubles, only at the edges: identity (a token table instead of a provider), DynamoDB and S3
(in-process), the model provider (scripted replies), the vector store rows and the enterprise
connectors behind the gateway. The A2A hop uses the SDK's HTTP client over an in-process ASGI
transport, so the wire protocol, bearer authentication and ownership checks are all exercised.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
from a2a.client import ClientCallContext, ClientConfig, ClientFactory

from ai_dlc.adapters.agent_registry.in_memory import InMemoryAgentRegistryRepository
from ai_dlc.adapters.approval import InMemoryApprovalRepository, InMemoryHumanIdentityVerifier
from ai_dlc.adapters.audit.dynamodb import DynamoDbAuditStore
from ai_dlc.adapters.authorization import (
    InMemoryAuthorizationAuditSink,
    InMemoryPlatformAdminRepository,
)
from ai_dlc.adapters.onboarding import InMemoryOnboardingStore
from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.adapters.tool_policy import InMemoryToolPolicyAuditSink, InMemoryToolPolicyRepository
from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
from ai_dlc.application.agent_harness import ExecutionStatus
from ai_dlc.application.agent_registry import AgentRegistry
from ai_dlc.application.approval import ApprovalService
from ai_dlc.application.audit.trail import AuditingApprovalRepository, AuditTrail
from ai_dlc.application.authentication import (
    AuthenticationService,
    BearerCredential,
    InvalidCredentialsError,
    ValidatedIdentityClaims,
)
from ai_dlc.application.authorization import AuthorizationService, RoleGrant, RolePolicy
from ai_dlc.application.capability_agents.catalog import capability_manifest
from ai_dlc.application.orchestrator.service import Orchestrator, a2a_transport
from ai_dlc.application.planning import PlanningService
from ai_dlc.application.routing import ClassifierFallback, DeterministicRouter
from ai_dlc.application.tool_policy import (
    GitOperation,
    GitTarget,
    ToolPolicy,
    ToolPolicyEffect,
    ToolPolicyRequest,
    ToolPolicyService,
)
from ai_dlc.application.workflow.recovery import RecoveryService
from ai_dlc.application.workspace.execution import TaskExecutionService
from ai_dlc.application.workspace.service import WorkspaceService
from ai_dlc.composition.capability_agents import (
    CapabilityHost,
    CapabilityHostDependencies,
    WorkspaceExecutionDirectory,
)
from ai_dlc.composition.console import build_console_services
from ai_dlc.domain.identity import (
    AdminPermission,
    Capability,
    InitiativeMembership,
    Principal,
    Role,
    ToolPermission,
)
from ai_dlc.domain.initiative import InitiativeProfile
from support.capability_host import DEPLOYMENTS, INITIATIVE, HostWorld
from support.capability_runtime import chunk, final_step, tool_step
from support.connections import ConnectionParts
from support.operational_backend import BUCKET, TABLE, DynamoBackend

OTHER_INITIATIVE = "field-operations"
PROVIDER = "test"

#: subject -> (display name, {initiative: role})
USERS = {
    "dana": ("Dana Developer", {INITIATIVE: Role.DEVELOPER}),
    "casey": ("Casey Reviewer", {INITIATIVE: Role.REVIEWER}),
    "ada": ("Ada Admin", {INITIATIVE: Role.INITIATIVE_ADMIN, OTHER_INITIATIVE: Role.VIEWER}),
    # A platform administrator (see PLATFORM_ADMINS) who also administers one initiative.
    "pat": ("Pat Platform", {INITIATIVE: Role.INITIATIVE_ADMIN}),
    "vic": ("Vic Viewer", {INITIATIVE: Role.VIEWER}),
    "finn": ("Finn Fieldworker", {OTHER_INITIATIVE: Role.DEVELOPER}),
}


PLATFORM_ADMINS = frozenset({"pat"})


def token_for(subject: str) -> str:
    return f"token-{subject}"


class TokenTable:
    """The identity-provider edge: a fixed table instead of signature validation."""

    def validate(self, credential: BearerCredential) -> ValidatedIdentityClaims:
        for subject in USERS:
            if credential.value == token_for(subject):
                return ValidatedIdentityClaims(
                    subject_id=subject, provider=PROVIDER, display_name=USERS[subject][0]
                )
        raise InvalidCredentialsError


class ModelEdge:
    """The model-provider edge: queued replies per capability, with a default that always works.

    A queue entry is a reply string, or ``{"fail": "..."}`` to make the provider call fail.
    """

    def __init__(self) -> None:
        self.queues: dict[str, list] = {}
        self.calls: list[str] = []
        self.seen: dict[tuple[str, str], int] = {}

    @staticmethod
    def capability_of(request) -> str:
        text = json.dumps(request.input, default=str)
        return "change_impact" if "impact of a proposed change" in text else "investigation"

    def enqueue(self, capability: str, *replies) -> None:
        self.queues.setdefault(capability, []).extend(replies)

    async def invoke_model(self, role, request, *, context):
        from support.capability_runtime import result

        capability = self.capability_of(request)
        self.calls.append(capability)
        queue = self.queues.get(capability, [])
        if queue:
            reply = queue.pop(0)
        else:
            key = (capability, context.request_id)
            self.seen[key] = self.seen.get(key, 0) + 1
            reply = self.default(capability, request, first=self.seen[key] % 2 == 1)
        if isinstance(reply, dict) and "fail" in reply:
            raise RuntimeError(reply["fail"])
        return result(context, output={"text": reply})

    @staticmethod
    def default(capability: str, request, *, first: bool) -> str:
        # One evidence search, then the answer that cites it.
        if first:
            return tool_step("knowledge_search", source="architecture", query="confirmation")
        if capability == "change_impact":
            dimensions = (
                "business_process",
                "application",
                "api",
                "data",
                "upstream",
                "downstream",
                "operational",
                "documentation",
            )
            return final_step(
                impacts=[
                    {
                        "dimension": "application",
                        "subject": "booking confirmation",
                        "support": "supported",
                        "assessment": "Confirmation sending depends on the email provider.",
                        "severity": "medium",
                        "evidence_ids": ["ev-1"],
                    }
                ],
                coverage=[
                    {"dimension": d, "status": "assessed", "reason": "architecture notes"}
                    if d == "application"
                    else {"dimension": d, "status": "not_assessed", "reason": "no source"}
                    for d in dimensions
                ],
            )
        return final_step(
            findings=[
                {
                    "finding_id": "f1",
                    "statement": "Confirmations wait on the email provider.",
                    "confidence": "medium",
                    "evidence_ids": ["ev-1"],
                }
            ]
        )


class ClassifierEdge:
    """The routing model edge: a keyword stand-in for the classifier's model call.

    Used only when deterministic routing cannot decide. Replies are queued per scenario;
    otherwise "impact" or "change" selects Change Impact and everything else Investigation.
    """

    def __init__(self) -> None:
        self.queue: list[str] = []
        self.calls = 0

    async def invoke_model(self, role, request, *, context):
        from ai_dlc.application.agent_harness import ExecutionResult

        self.calls += 1
        if self.queue:
            text = self.queue.pop(0)
        else:
            prompt = request.input["prompt"]
            content = prompt.split("<user_request>")[-1].split("</user_request>")[0].lower()
            capability = (
                "change_impact" if "impact" in content or "rename" in content else "investigation"
            )
            text = json.dumps(
                {
                    "capability": capability,
                    "confidence": 0.95,
                    "ambiguous": False,
                    "alternative_capabilities": [],
                    "reason_code": "clear_match",
                }
            )
        return ExecutionResult(
            status=ExecutionStatus.SUCCEEDED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            output={"text": text},
        )


class Dispatch(httpx.AsyncBaseTransport):
    """Routes an agent's public URL to its in-process ASGI app, like a service mesh would."""

    def __init__(self) -> None:
        self.apps: dict[str, httpx.ASGITransport] = {}

    def add(self, host: str, app) -> None:
        self.apps[host] = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self.apps[request.url.host].handle_async_request(request)
        except Exception:
            import traceback

            traceback.print_exc()
            raise


def second_initiative(profile: InitiativeProfile) -> InitiativeProfile:
    document = profile.model_dump(mode="json")
    document["initiative"]["id"] = OTHER_INITIATIVE
    document["initiative"]["name"] = "Field Operations"
    document["initiative"]["description"] = "A second initiative, to prove isolation."
    return InitiativeProfile.model_validate(document)


class FullStack:
    def __init__(self) -> None:
        self.models = ModelEdge()
        self.world = HostWorld(Capability.INVESTIGATION, executions=False)
        self.world.provider.script = self.models
        world = self.world
        enterprise = world.runtime.world
        self.initiatives = enterprise.initiatives
        # Auto routing is configured for the initiative: one named workflow and the classifier.
        document = self.initiatives.get(INITIATIVE).profile.model_dump(mode="json")
        document["routing"] = {
            "capabilities": [
                {"capability": c.value}
                for c in (Capability.INVESTIGATION, Capability.CHANGE_IMPACT)
            ],
            "workflows": [{"id": "triage", "capability": "investigation"}],
            "classifier": {"enabled": True},
        }
        self.initiatives.update(INITIATIVE, InitiativeProfile.model_validate(document))
        self.classifier_model = ClassifierEdge()
        self.initiatives.create(second_initiative(world.gov.profile))
        self.memberships = enterprise.memberships
        self.memberships._records.clear()
        for subject, (_, roles) in USERS.items():
            for initiative, role in roles.items():
                self.memberships._records[(subject, initiative)] = InitiativeMembership(
                    subject, initiative, (role,)
                )
        base = enterprise.resolver._roles.grants
        developer = next(g for g in base if g.role is Role.DEVELOPER)
        reviewer = next(g for g in base if g.role is Role.REVIEWER)
        everything = frozenset(Capability)
        self.roles = RolePolicy(
            (
                RoleGrant(
                    Role.DEVELOPER,
                    capabilities=everything,
                    tool_permissions=developer.tool_permissions | {ToolPermission.GIT_WRITE},
                ),
                RoleGrant(
                    Role.REVIEWER,
                    tool_permissions=frozenset({ToolPermission.ARTIFACT_READ}),
                    admin_permissions=reviewer.admin_permissions,
                ),
                RoleGrant(Role.VIEWER, tool_permissions=frozenset({ToolPermission.ARTIFACT_READ})),
                RoleGrant(
                    Role.INITIATIVE_ADMIN,
                    capabilities=everything,
                    tool_permissions=developer.tool_permissions,
                    admin_permissions=frozenset(
                        {
                            AdminPermission.INITIATIVE_POLICY_MANAGE,
                            AdminPermission.INITIATIVE_APPROVAL_MANAGE,
                            AdminPermission.INITIATIVE_MEMBERSHIP_MANAGE,
                        }
                    ),
                ),
                RoleGrant(
                    Role.PLATFORM_ADMIN,
                    admin_permissions=frozenset({AdminPermission.PLATFORM_MANAGE}),
                ),
            )
        )
        enterprise.resolver._roles = self.roles
        self.contexts = enterprise.resolver
        self.authorization = AuthorizationService(
            self.memberships,
            self.roles,
            InMemoryAuthorizationAuditSink(),
            # The explicit bootstrap, as trusted deployment configuration would name it.
            platform_admins=InMemoryPlatformAdminRepository(PLATFORM_ADMINS),
        )
        world.runtime.store.rows.append(
            chunk(INITIATIVE, "architecture", "Confirmations call the email provider.")
        )

        # Shared durable state: DynamoDB and S3 doubles behind the real adapters.
        self.backend = DynamoBackend(INITIATIVE)
        self.audit_store = DynamoDbAuditStore(self.backend.dynamodb, TABLE)
        self.audit = AuditTrail(self.audit_store)
        self.workspace_repository = DynamoDbWorkspaceRepository(self.backend.dynamodb, TABLE)

        tool_policy = ToolPolicyService(
            self.authorization,
            InMemoryToolPolicyRepository(
                tuple(
                    ToolPolicy(item, GitOperation.PUSH, ToolPolicyEffect.REQUIRE_APPROVAL)
                    for item in (INITIATIVE, OTHER_INITIATIVE)
                )
            ),
            InMemoryToolPolicyAuditSink(),
        )
        self.approval_repository = AuditingApprovalRepository(
            InMemoryApprovalRepository(), self.audit
        )
        self.approvals = ApprovalService(
            tool_policy,
            self.authorization,
            self.approval_repository,
            InMemoryHumanIdentityVerifier(frozenset(USERS)),
        )
        self.workspaces = WorkspaceService(
            self.contexts,
            self.authorization,
            self.workspace_repository,
            approvals=self.approval_repository,
            audit=self.audit,
        )

        # The capability hosts: real agents behind real A2A servers.
        self.registry = AgentRegistry(InMemoryAgentRegistryRepository())
        self.dispatch = Dispatch()
        self.hosts: dict[Capability, CapabilityHost] = {}
        for capability in (Capability.INVESTIGATION, Capability.CHANGE_IMPACT):
            host_name = f"{capability.value.replace('_', '-')}.agents.internal"
            config = world.config.model_copy(
                update={"capability": capability, "public_url": f"http://{host_name}/a2a"}
            )
            dependencies = {
                **world.dependencies,
                "authentication": AuthenticationService(TokenTable()),
                "executions": WorkspaceExecutionDirectory(self.workspace_repository),
            }
            host = CapabilityHost(config, CapabilityHostDependencies(**dependencies))
            self.hosts[capability] = host
            self.dispatch.add(host_name, host.app)
            self.registry.register(
                capability_manifest(
                    capability,
                    endpoint=config.public_url,
                    health={"status": "healthy", "checked_at": datetime.now(UTC)},
                )
            )

        self.orchestrator = Orchestrator(
            self.registry,
            self.contexts,
            self.authorization,
            a2a_transport(client_factory=self.client, call_context_factory=self.call_context),
        )
        self.planning = PlanningService(
            self.registry, self.contexts, self.authorization, self.backend.raw_plans()
        )
        self.recovery = RecoveryService(
            self.planning, self.orchestrator, self.backend.raw_executions(), poll_seconds=0.05
        )
        self.tasks = TaskExecutionService(self.workspaces, self.planning, self.recovery)

        # Connections: the real administration service over the stack's own Resource Binding
        # repository (the one the hosted agents resolve through) and model registry. Doubles:
        # the secret store (for AWS Secrets Manager) and each provider's live check.
        self.connections = ConnectionParts(
            self.authorization,
            self.audit,
            environment="dev",
            binding_repository=enterprise.binding_repository,
            model_repository=world.gov.reg.repo,
        )
        self._initial_bindings = dict(enterprise.binding_repository._records)

        router = DeterministicRouter(self.authorization)
        classifier = ClassifierFallback(router, self.classifier_model)
        services = build_console_services(
            contexts=self.contexts,
            authorization=self.authorization,
            initiatives=self.initiatives,
            memberships=self.memberships,
            onboarding_store=InMemoryOnboardingStore(
                self.initiatives._repository, self.memberships
            ),
            agent_registry=self.registry,
            router=router,
            classifier=classifier,
            approvals=self.approvals,
            approval_repository=self.approval_repository,
            workspaces=self.workspaces,
            audit=self.audit,
            audit_store=self.audit_store,
            # The environment the stack's Resource Bindings are registered in.
            environment="dev",
            **self.connections.console_arguments(),
        )
        self.app = RuntimeApp(
            Dependencies(
                AuthenticationService(TokenTable()),
                self.orchestrator,
                planning=self.planning,
                recovery=self.recovery,
                workspaces=self.workspaces,
                tasks=self.tasks,
                audit=self.audit_queries(),
                access=services.access,
                routing=services.routing,
                approval_review=services.approval_review,
                administration=services.administration,
                connections=services.connections,
                models=services.models,
                platform_audit=services.platform_audit,
                status=services.status,
            )
        )
        self.principals = {s: Principal(s, PROVIDER) for s in USERS}

    # -- the A2A hop ------------------------------------------------------------------------

    def client(self, card):
        http = httpx.AsyncClient(transport=self.dispatch)
        return ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create(card)

    @staticmethod
    def call_context(parent) -> ClientCallContext:
        # The orchestrator speaks for the authenticated user: their own credential, never a
        # shared service one, so the hosted agent authorizes exactly that principal.
        return ClientCallContext(
            state={"authenticated_parent": parent},
            service_parameters={
                "authorization": f"Bearer {token_for(parent.principal.subject_id)}"
            },
        )

    def audit_queries(self):
        from ai_dlc.application.audit.trail import AuditQueryService

        return AuditQueryService(self.workspaces, self.audit_store)

    # -- test control (not part of the platform; used to arrange scenarios) ------------------

    def reset_connections(self) -> None:
        """No connections, the initial assignments and secrets, every provider healthy."""
        parts = self.connections
        parts.connections._records.clear()
        parts.secret_store._versions.clear()
        records = parts.binding_repository._records
        records.clear()
        records.update(self._initial_bindings)
        for probe in parts.probes.values():
            probe.failure, probe.raises = None, None
            probe.rejected_versions.clear()
        parts.inventory.fail = False

    def reset_models(self) -> None:
        self.models.queues.clear()
        self.models.calls.clear()

    def seed_approval(self, workspace_id: str, task_id: str, requester: str = "dana") -> str:
        """A real approval request through the real service, linked to a real task."""
        profile = self.initiatives.get(INITIATIVE).profile
        revision = self.initiatives.get(INITIATIVE).current_revision
        repository = profile.integrations.git.repositories[0].id
        record = self.approvals.request_approval(
            ToolPolicyRequest(
                self.principals[requester],
                INITIATIVE,
                GitOperation.PUSH,
                GitTarget(repository, "feature/confirmation-retry"),
            ),
            profile=profile,
            request_key=f"fullstack-{task_id}",
            initiative_revision=revision,
        )
        from ai_dlc.application.workspace.service import LinkApproval

        self.workspaces.link_approval(
            LinkApproval(
                initiative_id=INITIATIVE,
                workspace_id=workspace_id,
                task_id=task_id,
                approval_id=record.approval_id,
            ),
            self.principals[requester],
        )
        return record.approval_id


__all__ = [
    "BUCKET",
    "DEPLOYMENTS",
    "ExecutionStatus",
    "FullStack",
    "INITIATIVE",
    "OTHER_INITIATIVE",
    "USERS",
    "asyncio",
    "token_for",
]
