"""One hosted capability agent, composed for AgentCore Runtime.

``dependencies`` is the ``AIDLC_CAPABILITY_DEPENDENCIES`` factory. The same image serves all
five capabilities; ``AIDLC_CAPABILITY_CAPABILITY`` selects which one a runtime hosts.

Live in this composition: bearer authentication, initiative and role resolution, model calls
through governance to Amazon Bedrock, knowledge retrieval through Resource Bindings to pgvector
(when an embedding model is configured), check records, artifacts and the execution directory
on the shared table.

Not connected, and failing closed rather than simulated (each is an integration dependency):

* Jira, ServiceNow and remote Git behind the AgentCore Gateway: no tool policy is seeded and
  the transport refuses, so no enterprise tool is offered or callable.
* The Git source for task workspaces (Implementation, Code Analysis): preparing a workspace
  answers ``RUNTIME_CONFIGURATION``.
* Generator provenance (Verification): no durable record exists, so an independent review
  reports ``independence_unverifiable``.

Model budgets, the idempotency store and the A2A task store are process-local here: correct
within one runtime session, not shared across sessions.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path

from ai_dlc.adapters.capability_agents.dynamodb import DynamoDbCheckRecordStore
from ai_dlc.adapters.gateway import InMemoryInvocationRecordStore
from ai_dlc.adapters.knowledge import PgVectorSearch, pg8000_connect
from ai_dlc.adapters.knowledge.pgvector import query_embedder
from ai_dlc.adapters.knowledge.rerank import BedrockReranker
from ai_dlc.adapters.local_workspace import (
    InMemoryCommitHandoffStore,
    InMemoryWorkspaceAuditSink,
    SafeProcessRunner,
    SubprocessWorkspaceExecutor,
    TemporaryWorkspaceManager,
)
from ai_dlc.adapters.model_governance import InMemoryGovernanceLedger
from ai_dlc.adapters.model_governance.bedrock import BedrockConverseProvider
from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
from ai_dlc.application.agent_harness import InMemoryIdempotencyStore, RoleProfiles
from ai_dlc.application.gateway import (
    GatewayCatalog,
    GatewayDiscovery,
    GatewayRuntimeAccess,
    TrustedInvocationRegistry,
)
from ai_dlc.application.knowledge import KnowledgeService
from ai_dlc.application.knowledge.hybrid import HybridRetriever
from ai_dlc.application.local_workspace import GovernedWorkspaceService, LocalWorkspaceToolHandler
from ai_dlc.application.local_workspace.ports import WorkspaceFailure
from ai_dlc.application.model_governance import (
    FallbackPlanner,
    GovernedModelClient,
    ModelGovernanceService,
)
from ai_dlc.application.observability.logs import KnowledgeRetrievalLogSink, SpanLogSink
from ai_dlc.application.observability.metrics import (
    EmfMetricSink,
    Fanout,
    KnowledgeMetricsObserver,
    MetricsTelemetry,
)
from ai_dlc.application.observability.tracing import TracingTelemetry
from ai_dlc.application.resource_bindings import ResourceType
from ai_dlc.composition.capability_agents import (
    CapabilityHostDependencies,
    WorkspaceExecutionDirectory,
)
from ai_dlc.composition.operational import build_operational_state

from .config import DeploymentConfigError, load_config
from .control_plane import _logger, _stdout_line
from .platform import AwsClients, Platform, build_platform
from .seed import load_seed


class GatewayNotConnected:
    """The AgentCore Gateway transport before its target functions and connectors exist."""

    def invoke(self, tool_name, arguments, *, context, message_id):
        raise RuntimeError("enterprise gateway is not connected in this deployment")


class GitSourceNotConnected:
    """The workspace Git source before a Git connector exists. Nothing is cloned."""

    def materialize(self, binding, destination, home, default_branch, timeout_seconds) -> None:
        raise WorkspaceFailure("RUNTIME_CONFIGURATION")


class NoRecordedProvenance:
    """No durable generator-provenance record exists, so independence cannot be shown."""

    async def generator_for(self, subject, context):
        return None


def build_agent_dependencies(
    platform: Platform,
    *,
    model_provider=None,
    vector_search=None,
    workspace_root: Path | None = None,
    connect=pg8000_connect,
) -> CapabilityHostDependencies:
    config, clients = platform.config, platform.clients
    profiles = RoleProfiles.defaults()
    provider = model_provider or BedrockConverseProvider(
        clients.bedrock_runtime, platform.model_registry
    )
    model_client = GovernedModelClient(
        provider,
        ModelGovernanceService(InMemoryGovernanceLedger(), platform.model_registry, profiles),
        FallbackPlanner(platform.model_registry, profiles),
    )

    settings = config.retrieval_settings
    if vector_search is None and config.embedding_model_id and clients.secretsmanager is not None:
        vector_search = PgVectorSearch(
            # The only secret type an agent runtime can resolve.
            platform.secrets(ResourceType.KNOWLEDGE),
            query_embedder(
                clients.bedrock_runtime,
                model_id=config.embedding_model_id,
                dimensions=config.embedding_dimensions,
                profile=config.embedding_profile,
            ),
            connect,
            lexical_timeout_ms=settings.lexical_timeout_ms,
            lexical_max_terms=settings.lexical_max_terms,
        )

    state = build_operational_state(
        dynamodb_client=clients.dynamodb,
        table_name=config.table_name,
        contexts=platform.contexts,
        authorization=platform.authorization,
        s3_client=clients.s3,
        bindings=platform.bindings,
        artifact_buckets=config.artifact_buckets,
        span_sinks=(SpanLogSink(_logger("ai_dlc.trace")),),
        metric_sinks=(EmfMetricSink(_stdout_line),),
        environment=config.environment,
    )

    knowledge = None
    if vector_search is not None:
        hybrid = None
        if config.retrieval_mode == "hybrid":
            reranker = None
            if config.rerank_model_arn is not None:
                if clients.bedrock_agent_runtime is None:
                    # Configured to rerank but given no client: refuse to start half-configured.
                    raise DeploymentConfigError(
                        "AIDLC_DEPLOY_RERANK_MODEL_ARN is set but no rerank client was built"
                    )
                reranker = BedrockReranker(
                    clients.bedrock_agent_runtime, model_arn=config.rerank_model_arn
                )
            hybrid = HybridRetriever(vector_search, reranker, settings)
        knowledge = KnowledgeService(
            platform.contexts,
            platform.bindings,
            vector_search,
            environment=config.environment,
            hybrid=hybrid,
            observers=(
                KnowledgeMetricsObserver(state.metrics),
                KnowledgeRetrievalLogSink(_logger("ai_dlc.knowledge")),
            ),
        )

    discovery = GatewayDiscovery(GatewayCatalog.from_handlers(), platform.tool_policies)
    gateway = GatewayRuntimeAccess(
        discovery,
        GatewayNotConnected(),
        TrustedInvocationRegistry(
            InMemoryInvocationRecordStore(),
            platform.contexts,
            gateway_id="not-connected",
            target_ids={"Jira": "none", "ServiceNow": "none", "RemoteGit": "none"},
        ),
    )

    root = workspace_root or Path(tempfile.mkdtemp(prefix="aidlc-workspaces-"))
    git = shutil.which("git")
    workspace_handler = None
    if git is not None:
        runner = SafeProcessRunner({"git": Path(git)})
        workspace_handler = LocalWorkspaceToolHandler(
            GovernedWorkspaceService(
                platform.tool_policy,
                platform.bindings,
                TemporaryWorkspaceManager(root, GitSourceNotConnected()),
                SubprocessWorkspaceExecutor(runner),
                InMemoryCommitHandoffStore(),
                InMemoryWorkspaceAuditSink(),
            )
        )

    return CapabilityHostDependencies(
        authentication=platform.authentication,
        contexts=platform.contexts,
        settings=platform.settings,
        model_client=model_client,
        model_registry=platform.model_registry,
        idempotency_store=InMemoryIdempotencyStore(),
        gateway_runtime=gateway,
        knowledge=knowledge,
        workspace_handler=workspace_handler,
        check_records=DynamoDbCheckRecordStore(clients.dynamodb, config.table_name),
        artifacts=state.artifacts,
        generators=NoRecordedProvenance(),
        executions=WorkspaceExecutionDirectory(
            DynamoDbWorkspaceRepository(clients.dynamodb, config.table_name)
        ),
        telemetry=Fanout(MetricsTelemetry(state.metrics), TracingTelemetry(state.tracer)),
    )


def boto_clients(region: str, *names: str) -> dict:
    """Only the clients this workload uses; each call is bounded so a slow service fails fast."""
    import boto3
    from botocore.config import Config

    settings = Config(
        region_name=region,
        connect_timeout=5,
        read_timeout=120,
        retries={"max_attempts": 3, "mode": "standard"},
    )
    return {name: boto3.client(name, config=settings) for name in names}


def rerank_client(region: str, timeout_ms: int):
    """The Bedrock Rerank client: one attempt, bounded by the configured rerank timeout.

    A retry inside the SDK would outlive the request budget; a failed or slow rerank falls back
    to the fused order instead.
    """
    import boto3
    from botocore.config import Config

    seconds = max(timeout_ms / 1000.0, 0.1)
    return boto3.client(
        "bedrock-agent-runtime",
        config=Config(
            region_name=region,
            connect_timeout=min(seconds, 2.0),
            read_timeout=seconds,
            retries={"total_max_attempts": 1, "mode": "standard"},
        ),
    )


def dependencies(environ: Mapping[str, str] | None = None) -> CapabilityHostDependencies:
    """Entry point named by ``AIDLC_CAPABILITY_DEPENDENCIES`` in the agent image."""
    config = load_config(environ if environ is not None else os.environ)
    made = boto_clients(config.region, "dynamodb", "s3", "secretsmanager", "bedrock-runtime")
    clients = AwsClients(
        dynamodb=made["dynamodb"],
        s3=made["s3"],
        secretsmanager=made["secretsmanager"],
        bedrock_runtime=made["bedrock-runtime"],
        bedrock_agent_runtime=(
            rerank_client(config.region, config.retrieval_settings.rerank_timeout_ms)
            if config.rerank_model_arn is not None
            else None
        ),
    )
    seed = load_seed(config.seed_uri, s3_client=clients.s3)
    return build_agent_dependencies(build_platform(config, seed, clients))
