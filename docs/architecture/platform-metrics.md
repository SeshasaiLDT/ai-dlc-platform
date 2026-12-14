# Platform metrics and operational dashboards (AIDLC-65)

Code: `ai_dlc.application.observability.metrics`, `metrics_query`;
definitions: `ai_dlc.adapters.observability.cloudwatch` and
`infrastructure/observability/`.

## Rules

1. **A fixed catalog.** `CATALOG` lists every metric with its kind, unit and
   labels. `Metrics.record` drops anything else.
2. **Bounded labels.** The only label keys are `initiative`, `capability`,
   `outcome`, `failure_domain`, `operation`, `status_class`, `tool`,
   `model_role`, `status`, `source`. There is no user, principal, task,
   execution, trace or free-text label; undeclared labels passed to `record`
   are discarded. Values must look like identifiers (otherwise `_invalid`) and
   each `(metric, label)` keeps at most 50 distinct values (500 initiatives,
   200 tools, 100 operations); further values become `_other`.
3. **Counted once, from committed state.** Execution and step metrics are
   produced by `ExecutionMetricsObserver`, which `RecoveryService` calls after
   each successful conditional save with the record before and after it.
   Idempotent admission, repeated resumes, status reads and other workers
   produce no extra counts. Durations use persisted timestamps.
4. **Every failure has a domain** (below).

## What is captured

| Signal | Metrics | Source |
| --- | --- | --- |
| Task success | `task.executions.admitted`, `.finished{outcome}`, `task.execution.passes{outcome}`, `task.executions.uncertain`, `step.attempts`, `step.retries`, `step.reconciliations`, `step.decided_without_dispatch` | committed execution transitions |
| Latency | `task.execution.duration_ms`, `step.attempt.duration_ms`, `a2a.dispatch.duration_ms`, `api.request.duration_ms`, `tool.duration_ms`, `model.call.duration_ms`, `gateway.tool.duration_ms` | persisted timestamps; spans |
| Model usage | `model.calls`, `model.invocations`, `model.tokens.input`, `model.tokens.output` | `TracedModelProvider` spans; model governance through `MetricsTelemetry` |
| Cost indicators | `model.cost.recorded`, `model.cost.estimated`, `model.budget.utilization`, `model.budget.exhausted`, `model.quota.exhausted`, `model.accounting.unknown` | model governance through `MetricsTelemetry` |
| Tool failures | `tool.invocations{outcome,failure_domain}`, `gateway.tool.calls{outcome,failure_domain}` | `TracedToolProvider` spans; `GatewayMetricsSink` |
| Knowledge retrieval | `knowledge.retrievals{mode,outcome,failure_domain}`, `knowledge.retrieval.stage.duration_ms{stage}`, `knowledge.retrieval.candidates{stage}`, `knowledge.retrieval.degraded{reason}` | `KnowledgeMetricsObserver`, called by `KnowledgeService` once per retrieval |
| Agent health and readiness | `agents.registered{status}`, `capability.agents.ready{capability}` | `PlatformCollector` reading the agent registry repository with the registry readiness policy (below) |
| Approval wait | `approval.decisions`, `approval.wait_ms`, `approval.pending`, `approval.pending.oldest_age_ms` | `MeteredApprovalRepository` (committed decisions); `PlatformCollector` |
| Failure roll-up | `failures{source,failure_domain}` | all of the above |
| Pipeline health | `telemetry.dropped{source}` | `PlatformCollector` |

`task.executions.finished` counts only terminal states (`succeeded`,
`cancelled`). `failed`, `partial` and `uncertain` executions can still be
resumed, so they are reported per pass in `task.execution.passes`.

Cost metrics are **indicators** from model governance accounting in the
governance currency. They are not billing data.

## Agent health versus readiness

Two gauges answer two different questions.

`agents.registered{status}` is **raw registered health**: the number of
registered agents by the status of their last health observation (`healthy`,
`degraded`, `unhealthy`, `unknown`), or `disabled`. The observation's age is
ignored. It is not a readiness signal.

`capability.agents.ready{capability}` is **dispatch readiness**: the number of
agents that `agent_registry.readiness.eligibility_reasons` — the rule
discovery and dispatch use — would accept for that capability at collection
time, under the trusted `ReadinessPolicy`:

- enabled;
- health status allowed by the policy (`degraded` counts only when
  `allow_degraded` is true);
- a health observation exists, is not in the future, and is no older than
  `max_health_age_seconds` (300 s by default);
- manifest version, A2A protocol version and binding are supported;
- the agent's major version matches `required_agent_majors` for that
  capability, when the policy sets one.

The gauge therefore falls to zero when observations go stale, with no
registration change, and the `NoReadyAgent<Capability>` alarms fire on that.

What it does **not** mean: permission grants are per principal and initiative,
so the collector evaluates no grants and takes none as input. The gauge counts
agents dispatchable to a principal who holds the permissions the agent
declares. A particular principal can have fewer eligible agents, or none, when
the gauge is positive. Zero means no principal can be served.

The policy is read on every collection from what dispatch enforces:
`orchestrator.readiness_policy`, else the `AgentRegistry`'s `policy`
(`build_operational_state` wires this from its `orchestrator` and `registry`
arguments). `readiness_policy=` is for a composition that passes neither;
with nothing configured the registry default applies.

## Platform versus dependency failures

`failure_domain(code)` maps a stable error code to who has to act:

| Domain | Meaning | Examples |
| --- | --- | --- |
| `platform` | Ours: storage, configuration, internal faults | `*_storage_failed`, `*_not_configured`, `plan_persistence_failed`, `interrupted` |
| `dependency` | A remote agent, tool or model | `remote_unavailable`, `remote_execution_failed`, `agent_not_found`, `invalid_output`, `provider_execution_failed` |
| `caller` | The request was refused or invalid | `authorization_failed`, `invalid_request`, `*_not_found`, `model_budget_exhausted` |
| `unclassified` | A code the table does not know | anything new |

Unknown codes are **not** guessed into a domain; the dashboard has an
"unclassified" widget and an alarm so they get classified. An attempt whose
remote outcome is unknown is counted as `dependency`.

The dashboard has separate widgets for `PLATFORM failures by source` and
`DEPENDENCY failures by source`, and separate alarms per source and domain.

## Segmentation and authorization

Initiative-segmented metrics are published with two dimension sets: with
`initiative`, and a roll-up without it. Capability, tool and model role are
dimensions of both.

- **In the application**: `metrics.initiative` (`MetricsQueryService`) returns
  only series labelled with the requested initiative, to a caller holding
  `initiative.policy.manage` in that initiative. The decision is audited.
  Roll-ups and platform-wide series are never returned. Members without the
  grant, and members of other initiatives, are refused.
- **In CloudWatch**: access is IAM. Anyone who can read the namespace can read
  every initiative's dimensions; restricting that is account and IAM design,
  not something this code enforces.

The application view reads a process-local aggregate (`InMemoryMetricSink`).
With more than one runtime instance it shows that instance's counts only; it is
for local use and tests. A reader over the monitoring backend is not
implemented.

## Emission

`Metrics(*sinks)` fans points out to sinks:

- `InMemoryMetricSink`: aggregation in process.
- `EmfMetricSink(write)`: one CloudWatch Embedded Metric Format JSON line per
  point, namespace `AIDLC/Platform`. It makes no AWS call.

A failing sink is counted in `Metrics.dropped` and never fails the work.

## Dashboards and alarms

`infrastructure/observability/alarms.json` (CloudFormation: alarms and the
dashboard) and `dashboard.json` are generated from the catalog; tests check
them against it. Alarms: platform failures (API, step, A2A), dependency
failures (step, A2A, tool, model, Gateway), unclassified failures, uncertain
executions, budget exhaustion, unknown accounting, slow approvals, no ready
agent per capability, telemetry drops.

These are definitions. **No dashboard or alarm is deployed**, and this story
does not include the product UI (Epic 10).

## Wiring

`build_operational_state(..., metric_sinks=[EmfMetricSink(print)],
agent_repository=<AgentRegistryRepository>, metric_initiatives=[...])` returns
`metrics`, `metric_queries` (pass as `Dependencies.metrics`) and `collector`.

Deployment code still has to:

- call `collector.collect()` on a schedule for the gauges (readiness is
  evaluated at collection time, so a stopped schedule freezes the gauge);
- pass `Fanout(MetricsTelemetry(metrics), TracingTelemetry(tracer))` as the
  model governance `TelemetryProvider`;
- pass `Fanout(GatewayMetricsSink(metrics), GatewayLogSink())` as the Gateway
  telemetry sink;
- wrap the approval repository in `MeteredApprovalRepository`;
- wrap agent tool and model providers in `TracedToolProvider` /
  `TracedModelProvider` (platform package only; see the tracing limitations).
