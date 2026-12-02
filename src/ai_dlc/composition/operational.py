"""Wire the Epic AIDLC-8 operational services over injected AWS clients.

Nothing here creates a client, a table or a bucket. A deployment factory builds boto3
clients with its own credentials and passes them in; tests pass the local doubles.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from ai_dlc.adapters.artifacts.dynamodb import DynamoDbArtifactRepository
from ai_dlc.adapters.artifacts.s3 import S3ArtifactBodyStore
from ai_dlc.adapters.audit.dynamodb import DynamoDbAuditStore
from ai_dlc.adapters.observability.dynamodb import DynamoDbTraceStore
from ai_dlc.adapters.planning.dynamodb import DynamoDbPlanRepository
from ai_dlc.adapters.s3.objects import S3ExecutionPayloadStore
from ai_dlc.adapters.workflow.dynamodb import DynamoDbExecutionRepository
from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
from ai_dlc.application.artifacts.service import ArtifactService
from ai_dlc.application.audit.trail import AuditQueryService, AuditTrail, ExecutionAudit
from ai_dlc.application.observability.metrics import (
    ExecutionMetricsObserver,
    InMemoryMetricSink,
    Metrics,
    PlatformCollector,
    SpanMetricsSink,
)
from ai_dlc.application.observability.metrics_query import MetricsQueryService
from ai_dlc.application.observability.trace_query import TraceQueryService
from ai_dlc.application.observability.tracing import ExecutionTraceObserver, Tracer
from ai_dlc.application.planning import PlanningService
from ai_dlc.application.workflow.recovery import RecoveryService
from ai_dlc.application.workspace.execution import TaskExecutionService
from ai_dlc.application.workspace.service import WorkspaceService


@dataclass(frozen=True)
class OperationalState:
    workspaces: WorkspaceService
    planning: PlanningService | None = None
    recovery: RecoveryService | None = None
    tasks: TaskExecutionService | None = None
    artifacts: ArtifactService | None = None
    tracer: Tracer | None = None
    traces: TraceQueryService | None = None
    metrics: Metrics | None = None
    metric_queries: MetricsQueryService | None = None
    collector: PlatformCollector | None = None
    audit: AuditTrail | None = None
    audit_queries: AuditQueryService | None = None


def build_operational_state(
    *,
    dynamodb_client,
    table_name: str,
    contexts,
    authorization,
    approvals=None,
    registry=None,
    orchestrator=None,
    s3_client=None,
    payload_bucket: str | None = None,
    bindings=None,
    artifact_buckets=None,
    span_sinks=(),
    metric_sinks=(),
    agent_repository=None,
    readiness_policy=None,
    metric_initiatives=(),
    redaction=None,
    retry_policy=None,
    plan_limits=None,
    environment: str = "runtime",
    clock=lambda: datetime.now(UTC),
    poll_seconds: float = 0.1,
) -> OperationalState:
    """`contexts`, `authorization` and `registry` must be the instances dispatch uses.

    With a registry, orchestrator and payload bucket the result also carries planning,
    recovery and task execution on shared DynamoDB state. Without them only the workspace
    service is built; the host then answers 503 for execution operations.
    """
    # Spans go to the trace store (for the workspace trace view) and to any extra sinks,
    # for example SpanLogSink for structured logs or an exporter to a tracing backend.
    trace_store = DynamoDbTraceStore(dynamodb_client, table_name)
    # Metrics are aggregated in process for the initiative view and sent to any extra
    # sinks, for example EmfMetricSink for CloudWatch.
    aggregate = InMemoryMetricSink()
    metrics = Metrics(aggregate, *metric_sinks, clock=clock)
    tracer = Tracer(trace_store, SpanMetricsSink(metrics), *span_sinks, clock=clock)
    # Call `collector.collect()` on a schedule to publish the point-in-time gauges.
    # Readiness gauges use the policy dispatch enforces, read on every collection: the
    # orchestrator's `readiness_policy` (which itself defaults to the registry's), else
    # the policy of `registry`, the AgentRegistry planning discovers through.
    # `readiness_policy` is only for a deployment that passes neither here.
    if readiness_policy is None and (registry is not None or orchestrator is not None):

        def readiness_policy():
            return getattr(orchestrator, "readiness_policy", None) or getattr(
                registry, "policy", None
            )

    collector = PlatformCollector(
        metrics,
        agents=agent_repository,
        approvals=approvals,
        initiatives=metric_initiatives,
        readiness=readiness_policy,
    )
    collector.sources.update(spans=lambda: tracer.dropped, metrics=lambda: metrics.dropped)
    # State changes carry their audit event in the same DynamoDB transaction. The same
    # trail can back the authorization, binding, registry, Gateway and approval bridges in
    # `ai_dlc.application.audit.trail`; those are wired where those services are built.
    audit_store = DynamoDbAuditStore(dynamodb_client, table_name)
    audit = AuditTrail(audit_store, clock=clock, policy=redaction)
    collector.sources["audit"] = lambda: audit.failures
    workspaces = WorkspaceService(
        contexts,
        authorization,
        DynamoDbWorkspaceRepository(dynamodb_client, table_name),
        approvals=approvals,
        environment=environment,
        clock=clock,
        audit=audit,
    )
    audit_queries = AuditQueryService(workspaces, audit_store, clock=clock)

    def artifacts(recovery=None):
        # `bindings` is the ResourceBindingRegistry; `artifact_buckets` maps each binding's
        # bucket alias to this deployment's bucket name.
        if bindings is None or s3_client is None or not artifact_buckets:
            return None
        return ArtifactService(
            workspaces,
            DynamoDbArtifactRepository(dynamodb_client, table_name),
            S3ArtifactBodyStore(s3_client, artifact_buckets),
            bindings,
            recovery=recovery,
            clock=clock,
            audit=audit,
        )

    if registry is None or orchestrator is None or s3_client is None or not payload_bucket:
        return OperationalState(
            workspaces=workspaces,
            artifacts=artifacts(),
            tracer=tracer,
            metrics=metrics,
            metric_queries=MetricsQueryService(workspaces, aggregate),
            collector=collector,
            audit=audit,
            audit_queries=audit_queries,
        )
    planning = PlanningService(
        registry,
        contexts,
        authorization,
        DynamoDbPlanRepository(dynamodb_client, table_name),
        limits=plan_limits,
        clock=clock,
    )
    recovery = RecoveryService(
        planning,
        orchestrator,
        DynamoDbExecutionRepository(
            dynamodb_client,
            table_name,
            S3ExecutionPayloadStore(s3_client, payload_bucket),
            audit=ExecutionAudit(audit),
        ),
        policy=retry_policy,
        clock=clock,
        poll_seconds=poll_seconds,
        observer=[ExecutionTraceObserver(tracer), ExecutionMetricsObserver(metrics)],
    )
    collector.sources["observers"] = lambda: recovery.observer_failures
    # Dispatch spans come from the orchestrator the deployment built; give it the tracer
    # unless it was constructed with one.
    if getattr(orchestrator, "tracer", None) is None:
        orchestrator.tracer = tracer
    return OperationalState(
        workspaces=workspaces,
        planning=planning,
        recovery=recovery,
        tasks=TaskExecutionService(workspaces, planning, recovery, clock=clock),
        artifacts=artifacts(recovery),
        tracer=tracer,
        traces=TraceQueryService(workspaces, recovery, trace_store),
        metrics=metrics,
        metric_queries=MetricsQueryService(workspaces, aggregate),
        collector=collector,
        audit=audit,
        audit_queries=audit_queries,
    )
