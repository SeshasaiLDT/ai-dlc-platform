"""The control plane: the browser-facing ``POST /invocations`` host, composed for AWS.

What is wired: authentication (OIDC), initiative and access reads, routing (deterministic),
workspaces, sessions, tasks, planning, durable execution and recovery, artifacts, traces,
metrics and the audit view, all on the shared DynamoDB table and S3 buckets, and the
orchestrator's A2A calls to the hosted agents.

What is deliberately not wired, so the host answers ``503 <service>_not_configured`` instead of
pretending: initiative and membership administration and approval review. Their stores are
process-local today (see ``seed.py``); changing them in one Lambda environment would change
nothing anywhere else.
"""

from __future__ import annotations

import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from time import monotonic

from a2a.client import ClientCallContext

from ai_dlc.adapters.agent_registry.in_memory import InMemoryAgentRegistryRepository
from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.application.agent_registry import AgentRegistry
from ai_dlc.application.agent_registry.models import AgentHealth
from ai_dlc.application.capability_agents.catalog import capability_manifest
from ai_dlc.application.observability.logs import SpanLogSink
from ai_dlc.application.observability.metrics import EmfMetricSink
from ai_dlc.application.orchestrator.service import Orchestrator, a2a_transport
from ai_dlc.application.routing import DeterministicRouter
from ai_dlc.composition.console import build_console_services
from ai_dlc.composition.operational import build_operational_state

from .platform import Platform

#: The caller's own bearer token for the request being served. Set by ``BearerScope`` from the
#: Authorization header and read only when the orchestrator calls a hosted agent, so the agent
#: authenticates and authorizes the same user. It is never logged, stored or put in a message.
_BEARER: ContextVar[str | None] = ContextVar("aidlc_request_bearer", default=None)
_SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"


def outbound_call_context(parent) -> ClientCallContext:
    token = _BEARER.get()
    if not token:
        raise PermissionError("no caller credential to delegate with")
    # AgentCore keys microVM isolation on this header: one session per execution. It must be
    # at least 33 characters.
    session = f"aidlc-{parent.session_id}".ljust(33, "0")[:256]
    return ClientCallContext(
        state={"authenticated_parent": parent},
        service_parameters={"authorization": f"Bearer {token}", _SESSION_HEADER: session},
    )


class AgentHealthMonitor:
    """Keeps registry health current from the hosting control plane, not from the agents.

    ``probe(capability)`` returns a registry health status. A probe that raises is recorded as
    ``unhealthy``: an agent whose state cannot be read is not dispatched to.
    """

    def __init__(self, registry: AgentRegistry, agents: dict, probe, *, interval_seconds=60.0):
        self._registry, self._agents, self._probe = registry, agents, probe
        self._interval, self._due = interval_seconds, 0.0

    def refresh_if_due(self) -> None:
        now = monotonic()
        if now < self._due:
            return
        self._due = now + self._interval
        for capability, agent_id in self._agents.items():
            try:
                status = self._probe(capability)
            except Exception:  # noqa: BLE001 - unknown state is not healthy
                status = "unhealthy"
            try:
                current = self._registry.get(agent_id)
                self._registry.observe_health(
                    agent_id,
                    AgentHealth(status=status, checked_at=datetime.now(UTC)),
                    expected_revision=current.revision,
                )
            except Exception:  # noqa: BLE001, S110 - a lost observation ages out on its own
                pass


def agentcore_probe(client, runtimes: dict):
    """Health from the AgentCore control plane: READY is healthy, everything else is not."""

    def probe(capability) -> str:
        runtime_id = runtimes.get(capability)
        if client is None or runtime_id is None:
            return "unknown"
        status = client.get_agent_runtime(agentRuntimeId=runtime_id).get("status")
        return "healthy" if status == "READY" else "unhealthy"

    return probe


class BearerScope:
    """ASGI wrapper: exposes the request's bearer to outbound delegation, refreshes health."""

    def __init__(self, app: RuntimeApp, monitor: AgentHealthMonitor | None = None) -> None:
        self.app, self._monitor = app, monitor

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        header = dict(scope.get("headers", [])).get(b"authorization", b"").decode()
        token = _BEARER.set(header[7:] if header.startswith("Bearer ") else None)
        try:
            if self._monitor is not None and scope.get("path") == "/invocations":
                self._monitor.refresh_if_due()
            await self.app(scope, receive, send)
        finally:
            _BEARER.reset(token)


def build_control_plane(platform: Platform, *, client_factory=None, probe=None) -> BearerScope:
    config, clients = platform.config, platform.clients
    registry = AgentRegistry(InMemoryAgentRegistryRepository())
    agents = {}
    for capability, endpoint in config.agent_endpoints.items():
        # Registered with unknown health: nothing is dispatched until a probe says healthy.
        manifest = capability_manifest(capability, endpoint=endpoint)
        registry.register(manifest)
        agents[capability] = manifest.agent_id
    monitor = AgentHealthMonitor(
        registry, agents, probe or agentcore_probe(clients.agentcore_control, config.agent_runtimes)
    )
    orchestrator = Orchestrator(
        registry,
        platform.contexts,
        platform.authorization,
        a2a_transport(client_factory=client_factory, call_context_factory=outbound_call_context),
        timeout_seconds=840,
    )
    state = build_operational_state(
        dynamodb_client=clients.dynamodb,
        table_name=config.table_name,
        contexts=platform.contexts,
        authorization=platform.authorization,
        registry=registry,
        orchestrator=orchestrator,
        s3_client=clients.s3,
        payload_bucket=config.payload_bucket,
        bindings=platform.bindings,
        artifact_buckets=config.artifact_buckets,
        span_sinks=(SpanLogSink(_logger("ai_dlc.trace")),),
        metric_sinks=(EmfMetricSink(_stdout_line),),
        metric_initiatives=tuple(p.initiative.id for p in platform.seed.initiatives),
        environment=config.environment,
    )
    console = build_console_services(
        contexts=platform.contexts,
        authorization=platform.authorization,
        initiatives=platform.initiatives,
        memberships=platform.memberships,
        environment=config.environment,
        agent_registry=registry,
        router=DeterministicRouter(platform.authorization),
        workspaces=state.workspaces,
        artifacts=state.artifacts,
        audit=state.audit,
    )
    app = RuntimeApp(
        Dependencies(
            platform.authentication,
            orchestrator,
            planning=state.planning,
            recovery=state.recovery,
            workspaces=state.workspaces,
            tasks=state.tasks,
            artifacts=state.artifacts,
            traces=state.traces,
            metrics=state.metric_queries,
            audit=state.audit_queries,
            access=console.access,
            routing=console.routing,
            approval_review=console.approval_review,
            administration=console.administration,
            tracer=state.tracer,
        )
    )
    return BearerScope(app, monitor)


def _stdout_line(line: str) -> None:
    sys.stdout.write(line + "\n")


def _logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger
