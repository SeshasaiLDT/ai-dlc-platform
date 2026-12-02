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
| Agent health | `agents.registered{status}`, `capability.agents.ready{capability}` | `PlatformCollector` reading the agent registry repository |
| Approval wait | `approval.decisions`, `approval.wait_ms`, `approval.pending`, `approval.pending.oldest_age_ms` | `MeteredApprovalRepository` (committed decisions); `PlatformCollector` |
| Failure roll-up | `failures{source,failure_domain}` | all of the above |
| Pipeline health | `telemetry.dropped{source}` | `PlatformCollector` |

`task.executions.finished` counts only terminal states (`succeeded`,
`cancelled`). `failed`, `partial` and `uncertain` executions can still be
resumed, so they are reported per pass in `task.execution.passes`.

Cost metrics are **indicators** from model governance accounting in the
governance currency. They are not billing data.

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

- call `collector.collect()` on a schedule for the gauges;
- pass `Fanout(MetricsTelemetry(metrics), TracingTelemetry(tracer))` as the
  model governance `TelemetryProvider`;
- pass `Fanout(GatewayMetricsSink(metrics), GatewayLogSink())` as the Gateway
  telemetry sink;
- wrap the approval repository in `MeteredApprovalRepository`;
- wrap agent tool and model providers in `TracedToolProvider` /
  `TracedModelProvider` (platform package only; see the tracing limitations).
