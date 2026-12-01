"""Reusable offline conformance composition for independently implemented capability agents.

Only the SDK transport and authentication channel are local doubles. Registry, policy,
planning, persistence, recovery, lifecycle and A2A wire adapters are real application code.
"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from a2a.client import ClientCallContext
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.types import StreamResponse

from ai_dlc.adapters.agent_registry.in_memory import InMemoryAgentRegistryRepository
from ai_dlc.adapters.authorization import (
    InMemoryAuthorizationAuditSink,
    InMemoryMembershipRepository,
)
from ai_dlc.adapters.initiatives import InMemoryInitiativeRepository, InMemoryRegistryEventSink
from ai_dlc.adapters.planning.sqlite import SQLitePlanRepository
from ai_dlc.adapters.workflow.sqlite import SQLiteExecutionRepository
from ai_dlc.application.agent_harness import (
    A2AServerAdapter,
    ExecutionResult,
    ExecutionStatus,
    create_agent_context,
)
from ai_dlc.application.agent_registry import AgentManifest, AgentRegistry
from ai_dlc.application.authorization import AuthorizationService, RoleGrant, RolePolicy
from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection, GatewayContextResolver
from ai_dlc.application.initiatives import InitiativeRegistry
from ai_dlc.application.orchestrator.service import Orchestrator, a2a_transport
from ai_dlc.application.planning import PlanningService
from ai_dlc.application.workflow.recovery import RecoveryService
from ai_dlc.domain.identity import Capability, InitiativeMembership, Principal, Role, ToolPermission
from ai_dlc.domain.initiative import load_initiative_profile

INPUT_SCHEMA = {
    "type": "object",
    "required": ["value"],
    "properties": {"value": {"type": "string"}},
}
OUTPUT_SCHEMA = {
    "type": "object",
    "required": ["echo", "evidence"],
    "properties": {
        "echo": {"type": "object"},
        "evidence": {"type": "array"},
    },
}


class ContractAgent:
    """Small test reference agent; replace its factory to test another implementation."""

    def __init__(self, *, mode="success", seen=None):
        self.mode, self.seen = mode, seen if seen is not None else []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def execute(self, request, *, context):
        self.seen.append((request, context))
        if self.mode == "failure":
            raise RuntimeError("private remote diagnostic")
        if self.mode == "timeout":
            await asyncio.Event().wait()
        output = {
            "echo": request.input,
            "evidence": [{"source_id": "source-1", "citation": "opaque-ref"}],
        }
        if self.mode == "malformed":
            output = {"unexpected": True}
        return ExecutionResult(
            status=ExecutionStatus.SUCCEEDED,
            output=output,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
        )


class EventQueue:
    def __init__(self):
        self.events = []

    async def enqueue_event(self, event):
        self.events.append(event)


class OrchestrationConformance:
    def __init__(self, directory, *, capabilities=frozenset(Capability)):
        self.principal = Principal("conformance-user", "offline")
        profile = load_initiative_profile(
            Path(__file__).resolve().parents[2]
            / "configs/initiatives/examples/travel-platform.yaml"
        )
        self.initiative_id = profile.initiative.id
        initiatives = InitiativeRegistry(
            InMemoryInitiativeRepository(), InMemoryRegistryEventSink()
        )
        initiatives.create(profile)
        memberships = InMemoryMembershipRepository(
            (
                InitiativeMembership(
                    self.principal.subject_id, self.initiative_id, (Role.DEVELOPER,)
                ),
            )
        )
        roles = RolePolicy(
            (
                RoleGrant(
                    Role.DEVELOPER,
                    capabilities=capabilities,
                    tool_permissions=frozenset({ToolPermission.JIRA_READ}),
                ),
            )
        )
        self.contexts = GatewayContextResolver(initiatives, memberships, roles)
        self.authorization = AuthorizationService(
            memberships, roles, InMemoryAuthorizationAuditSink()
        )
        self.registry = AgentRegistry(InMemoryAgentRegistryRepository())
        self.endpoints = {}
        self.calls = []
        self.orchestrator = Orchestrator(
            self.registry,
            self.contexts,
            self.authorization,
            a2a_transport(
                client_factory=self.client,
                call_context_factory=lambda parent: ClientCallContext(
                    state={"authenticated_parent": parent}
                ),
            ),
        )
        self.planning = PlanningService(
            self.registry,
            self.contexts,
            self.authorization,
            SQLitePlanRepository(directory / "plans.db"),
        )
        self.recovery = RecoveryService(
            self.planning, self.orchestrator, SQLiteExecutionRepository(directory / "executions.db")
        )

    def register(self, agent_id, capability, factory, *, permissions=frozenset()):
        endpoint = f"https://{agent_id}.example.invalid/a2a"
        self.endpoints[endpoint] = factory
        return self.registry.register(
            AgentManifest(
                agent_id=agent_id,
                name=agent_id,
                description="Offline conformance participant",
                agent_version="1.0.0",
                capabilities=(capability.value,),
                a2a_endpoint=endpoint,
                input_schema=INPUT_SCHEMA,
                output_schema=OUTPUT_SCHEMA,
                permissions=permissions,
                health={"status": "healthy", "checked_at": datetime.now(UTC)},
            )
        )

    def client(self, card):
        harness = self
        endpoint = card.supported_interfaces[0].url
        factory = self.endpoints[endpoint]

        class LocalSDKTransport:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def send_message(self, wire, *, context):
                # This state is an authenticated transport double, never business/wire claims.
                parent = context.state["authenticated_parent"]
                harness.calls.append((endpoint, wire, parent))
                server = RequestContext(
                    ServerCallContext(state={"authenticated_parent": parent}),
                    request=wire,
                    task_id=uuid4().hex,
                    context_id=parent.session_id,
                )

                def trusted(incoming):
                    bound = incoming.call_context.state["authenticated_parent"]
                    resolved = harness.contexts.resolve(
                        AuthenticatedRuntimeSelection(
                            bound.principal,
                            bound.initiative_id,
                            "conformance",
                            bound.correlation_id,
                        )
                    )
                    return create_agent_context(
                        task_id=incoming.task_id,
                        authorization=resolved.resolution.authorization,
                        request_id=bound.request_id,
                        correlation_id=bound.correlation_id,
                        trace_id=bound.trace_id,
                        session_id=bound.session_id,
                        deadline=bound.deadline,
                    )

                queue = EventQueue()
                await A2AServerAdapter(factory, trusted).execute(server, queue)
                yield StreamResponse(task=queue.events[0])

        return LocalSDKTransport()
