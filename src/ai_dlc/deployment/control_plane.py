"""The control plane: the browser-facing ``POST /invocations`` host, composed for AWS.

What is wired: authentication (OIDC), initiative and access reads, routing (deterministic),
workspaces, sessions, tasks, planning, durable execution and recovery, artifacts, traces,
metrics and the audit view, all on the shared DynamoDB table and S3 buckets, and the
orchestrator's A2A calls to the hosted agents.

Configuration has two modes (``AIDLC_DEPLOY_CONFIGURATION_STORE``):

* ``seed`` (default): initiatives, memberships, bindings and model deployments are read-only,
  from the seed. Administration, connections and model configuration answer
  ``503 <service>_not_configured`` instead of pretending: changing a process-local store in one
  Lambda environment would change nothing anywhere else.
* ``dynamodb``: they are durable in the operational table and administered through the
  console: initiative configuration and memberships, connections and their assignments, and
  model deployments. Connection checks call the providers and read connection secrets, so
  this mode needs the Secrets Manager client and outbound HTTPS to the approved hosts.

Approval review is wired in ``dynamodb`` mode, over the durable approval store the Gateway
target functions enforce (``approvals.py``). In ``seed`` mode it answers 503.
"""

from __future__ import annotations

import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from time import monotonic

from a2a.client import ClientCallContext

from ai_dlc.adapters.agent_registry.in_memory import InMemoryAgentRegistryRepository
from ai_dlc.adapters.connections.lambda_checker import LambdaConnectionChecker
from ai_dlc.adapters.model_registry.bedrock_inventory import BedrockModelInventory
from ai_dlc.adapters.onboarding import DynamoDbOnboardingStore
from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.application.agent_registry import AgentRegistry
from ai_dlc.application.agent_registry.models import AgentHealth
from ai_dlc.application.audit.trail import AuditingApprovalRepository
from ai_dlc.application.capability_agents.catalog import capability_manifest
from ai_dlc.application.console.connections import RetrievalView
from ai_dlc.application.console.status import DeploymentFacts
from ai_dlc.application.observability.logs import SpanLogSink
from ai_dlc.application.observability.metrics import EmfMetricSink
from ai_dlc.application.orchestrator.service import Orchestrator, a2a_transport
from ai_dlc.application.resource_bindings import ResourceType
from ai_dlc.application.routing import DeterministicRouter
from ai_dlc.application.secrets import ConnectionSecrets, SecretAccessDeniedError
from ai_dlc.composition.console import build_console_services
from ai_dlc.composition.operational import build_operational_state

from .approvals import approval_repository, approval_service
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


def lambda_checker(platform: Platform) -> LambdaConnectionChecker | None:
    """Validation is done by the dedicated functions; this workload only invokes them."""
    config, clients = platform.config, platform.clients
    if clients.lambda_ is None or not (config.connection_validator or config.knowledge_validator):
        return None
    connections, catalog = platform.connections, platform.connection_catalog

    def function_for(connection_id: str) -> str | None:
        connection = connections.find(connection_id)
        descriptor = None if connection is None else catalog.find(connection.provider_id)
        if descriptor is None:
            return config.connection_validator or config.knowledge_validator
        if descriptor.resource_type is ResourceType.KNOWLEDGE:
            return config.knowledge_validator
        return config.connection_validator

    return LambdaConnectionChecker(clients.lambda_, function_for)


def deployment_facts(platform: Platform, *, checker_wired: bool, approvals: bool):
    """What this deployment was composed with, for ``platform.status``. Configuration only:
    it says a workload is wired, not that a provider is reachable."""
    config = platform.config
    missing = {}
    if not (checker_wired and config.connection_validator):
        missing["connection_validation"] = "validator_not_deployed"
    if not (checker_wired and config.knowledge_validator):
        missing["knowledge_validation"] = "validator_not_deployed"
    if not config.gateway_connected:
        missing["enterprise_gateway"] = "gateway_not_configured"
    if not approvals:
        missing["durable_approvals"] = "approvals_not_durable"
    if platform.clients.bedrock is None:
        missing["model_inventory"] = "inventory_not_configured"
    return DeploymentFacts(
        configuration_store=config.configuration_store,
        unavailable=missing,
        gateway_targets=frozenset(config.gateway_targets),
    )


class NoSecretAccess:
    """The control plane's secret store: there is none. Any read is refused."""

    def get(self, name: str):
        raise SecretAccessDeniedError


def connection_services(platform: Platform, state, *, connection_checker=None) -> dict:
    """Connection and model administration, only over durable, shared configuration.

    No secret store is involved. The control plane derives the one valid secret name for a
    connection and never reads it; live checks go to ``connection_checker``.
    """
    config, clients = platform.config, platform.clients
    if platform.connections is None:
        return {}
    catalog = platform.connection_catalog
    checker = connection_checker or lambda_checker(platform)
    settings = config.retrieval_settings
    return dict(
        connections=platform.connections,
        connection_catalog=catalog,
        # Names only. This store refuses every read, so a mistake here cannot leak a secret.
        connection_secrets=ConnectionSecrets(
            NoSecretAccess(), environment=config.environment, prefix=config.secret_prefix
        ),
        connection_checker=checker,
        deployment_facts=deployment_facts(
            platform, checker_wired=checker is not None, approvals=True
        ),
        onboarding_store=DynamoDbOnboardingStore(clients.dynamodb, config.table_name),
        bindings=platform.bindings,
        retrieval=RetrievalView(
            mode=config.retrieval_mode,
            reranking=config.rerank_model_arn is not None,
            embedding_profile=config.embedding_profile,
            embedding_dimensions=config.embedding_dimensions,
            candidates_per_leg=settings.candidates_per_leg,
            rerank_candidates=settings.rerank_candidates,
        ),
        model_admin=platform.model_admin,
        model_reader=platform.model_registry,
        model_inventory=BedrockModelInventory(clients.bedrock, region=config.region)
        if clients.bedrock is not None
        else None,
        audit_store=state.audit.store,
    )


def build_control_plane(
    platform: Platform, *, client_factory=None, probe=None, connection_checker=None
) -> BearerScope:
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
    # Approvals are durable with durable configuration: the record a reviewer decides here
    # is the one the Gateway target functions check.
    approvals = approval_repository(platform) if platform.connections is not None else None
    state = build_operational_state(
        dynamodb_client=clients.dynamodb,
        table_name=config.table_name,
        contexts=platform.contexts,
        authorization=platform.authorization,
        approvals=approvals,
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
        **(
            {}
            if approvals is None
            else dict(
                approval_repository=AuditingApprovalRepository(approvals, state.audit),
                approvals=approval_service(
                    platform, AuditingApprovalRepository(approvals, state.audit)
                ),
            )
        ),
        **connection_services(platform, state, connection_checker=connection_checker),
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
            connections=console.connections,
            models=console.models,
            platform_audit=console.platform_audit,
            status=console.status,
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
