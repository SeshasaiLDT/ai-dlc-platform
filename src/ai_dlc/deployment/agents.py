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

import math
import os
import shutil
import tempfile
from collections.abc import Mapping
from functools import partial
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
from ai_dlc.adapters.local_workspace.provider_source import ProviderGitMaterializer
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

from .approvals import LinkedApprovalLookup, approval_repository
from .config import DeploymentConfigError, load_config
from .control_plane import _logger, _stdout_line
from .platform import AwsClients, Platform, build_platform
from .seed import load_seed


class GatewayNotConnected:
    """The transport of a deployment with no AgentCore Gateway configured: it fails closed."""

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
    connect=None,
    gateway_transport=None,
    gateway_sign=None,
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
    hybrid_mode = config.retrieval_mode == "hybrid"
    if vector_search is None and config.embedding_model_id and clients.secretsmanager is not None:
        # In hybrid mode nothing the database does for a request may outlast its budget: not
        # the wait for a connection or a reply, and not a statement.
        budget = settings.budget_ms if hybrid_mode else SEMANTIC_STATEMENT_TIMEOUT_MS
        bound_ms = min(SEMANTIC_STATEMENT_TIMEOUT_MS, budget)
        vector_search = PgVectorSearch(
            # The only secret type an agent runtime can resolve.
            platform.secrets(ResourceType.KNOWLEDGE),
            query_embedder(
                # Retrieval's own client when one was built: short timeouts, one retry. The
                # generation client waits minutes for a model and must not be used to embed.
                clients.bedrock_retrieval or clients.bedrock_runtime,
                model_id=config.embedding_model_id,
                dimensions=config.embedding_dimensions,
                profile=config.embedding_profile,
            ),
            connect or partial(pg8000_connect, timeout=math.ceil(bound_ms / 1000)),
            statement_timeout_ms=bound_ms,
            lexical_timeout_ms=settings.lexical_timeout_ms,
            lexical_max_terms=settings.lexical_max_terms,
            # With durable configuration a knowledge store is a connection like any other:
            # its status, assignment and validation are checked before every query.
            runtime=platform.connection_runtime(ResourceType.KNOWLEDGE),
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
        if hybrid_mode:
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
    if config.gateway_connected and (gateway_transport is not None or gateway_sign is not None):
        # Enterprise tools leave the runtime only as MCP calls to the Gateway. The runtime
        # holds no provider credential and reaches no provider: the target functions do.
        from ai_dlc.adapters.connections.client import provider_http_client
        from ai_dlc.adapters.gateway.transport import AgentCoreGatewayTransport

        from .gateway_target import invocation_registry

        gateway = GatewayRuntimeAccess(
            discovery,
            gateway_transport
            or AgentCoreGatewayTransport(
                config.gateway_url, sign=gateway_sign, client_factory=provider_http_client
            ),
            invocation_registry(platform),
        )
    else:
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
        # A workspace is cloned from the provider the bound connection names, with that
        # connection's credential, after the same checks every use of a connection passes.
        # Without durable configuration there are no connections: nothing is cloned.
        git_runtime = (
            platform.connection_runtime(ResourceType.GIT_REPOSITORY)
            if clients.secretsmanager is not None
            else None
        )
        if git_runtime is None:
            source = GitSourceNotConnected()
        else:
            # Credential helpers live beside the workspaces, never inside one.
            helpers = Path(tempfile.mkdtemp(prefix="aidlc-git-helpers-"))
            helpers.chmod(0o700)
            source = ProviderGitMaterializer(git_runtime, runner, helper_root=helpers)
        workspace_handler = LocalWorkspaceToolHandler(
            GovernedWorkspaceService(
                platform.tool_policy,
                platform.bindings,
                TemporaryWorkspaceManager(root, source),
                SubprocessWorkspaceExecutor(runner),
                InMemoryCommitHandoffStore(),
                InMemoryWorkspaceAuditSink(),
            )
        )

    workspace_repository = DynamoDbWorkspaceRepository(clients.dynamodb, config.table_name)
    executions = WorkspaceExecutionDirectory(workspace_repository)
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
        executions=executions,
        **(
            {}
            if platform.connections is None
            else {
                "approvals": LinkedApprovalLookup(
                    executions, workspace_repository, approval_repository(platform)
                )
            }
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


#: Statement and socket bound of the semantic-only path, unchanged by hybrid retrieval.
SEMANTIC_STATEMENT_TIMEOUT_MS = 10_000
#: Attempts of one query embedding: the call and a single retry.
EMBEDDING_ATTEMPTS = 2


def retrieval_client(region: str, timeout_ms: int):
    """The Bedrock Runtime client retrieval embeds questions with.

    Separate from the generation client, whose 120-second read timeout and three attempts suit a
    model that streams an answer and would let one stalled embedding hold a worker for minutes.
    Here one attempt waits at most ``timeout_ms`` for a reply and there is one retry, so a call
    ends within about twice that plus connection time, whatever the caller's deadline was.
    """
    import boto3
    from botocore.config import Config

    seconds = max(timeout_ms / 1000.0, 0.1)
    return boto3.client(
        "bedrock-runtime",
        config=Config(
            region_name=region,
            connect_timeout=min(seconds, 2.0),
            read_timeout=seconds,
            retries={"total_max_attempts": EMBEDDING_ATTEMPTS, "mode": "standard"},
        ),
    )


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
        bedrock_retrieval=(
            retrieval_client(config.region, config.retrieval_settings.embedding_timeout_ms)
            if config.embedding_model_id
            else None
        ),
        bedrock_agent_runtime=(
            rerank_client(config.region, config.retrieval_settings.rerank_timeout_ms)
            if config.rerank_model_arn is not None
            else None
        ),
    )
    seed = load_seed(config.seed_uri, s3_client=clients.s3)
    sign = None
    if config.gateway_connected:
        import botocore.session

        from ai_dlc.adapters.gateway.transport import sigv4_signer

        sign = sigv4_signer(botocore.session.get_session(), config.region)
    return build_agent_dependencies(
        # Agent runtimes read configuration; only the control plane bootstraps it.
        build_platform(config, seed, clients, bootstrap=False),
        gateway_sign=sign,
    )
