# Distributed tracing and correlation (AIDLC-64)

One workspace task is one trace. This document describes the identifiers, where
spans are produced, what they may contain, and the contract the UI (Epic 10)
reads.

## Identifiers

| Identifier | Issued by | Meaning |
| --- | --- | --- |
| `trace_id` | `RecoveryService.start`, once per execution, persisted | Joins every span of the task. |
| `correlation_id` | equals the workspace `task_id` for task executions (AIDLC-62) | The business handle: logs, audit events and Gateway telemetry carry it. |
| `request_id` | plan request ID for execution spans; per HTTP call for `api.request` | One request. |
| `execution_id` | `RecoveryService.start` | The durable execution; it is the A2A `session_id`. |
| `task_id` (span field) | derived per step at admission | The step-level task; sent on the A2A wire. |
| `span_id` | see below | One timed operation. |

All of them are issued by the platform. A caller cannot choose a trace ID, so a
request cannot attach itself to another task's trace. Identifiers are not
authority: holding a trace ID grants nothing (see *Trace retrieval*).

### Propagation

```
UI ──POST /invocations──▶ API host ──▶ TaskExecutionService ──▶ RecoveryService
      x-request-id, x-trace-id ◀──        (correlation = task_id)   (trace_id persisted)
                                                                        │ DispatchLineage
                                                                        ▼
                                                                  Orchestrator ──A2A──▶ agent
                                                             metadata.ai_dlc{trace_id,                 │ AgentContext
                                                             correlation_id, request_id,               ▼
                                                             session_id}                    MCP tools / model calls
```

- **API**: every response carries `x-request-id`; a response about an execution
  also carries that execution's `x-trace-id`, and the body contains
  `execution.trace_id`.
- **Orchestrator → agent**: unchanged from Epic 7. `trace_id`, `correlation_id`,
  `request_id` and `session_id` travel in the A2A message metadata. No field was
  added to the wire contract; `parent_span_id` stays inside the platform.
- **Agent → MCP / model**: the harness already places the same identifiers in
  `AgentContext`, and the MCP client rejects results whose identifiers do not
  match. `TracedToolProvider` and
  `TracedModelProvider` wrap those providers to time each call.

## Spans

| Name | Kind | Produced by | ID | Parent |
| --- | --- | --- | --- | --- |
| `execution.admitted` | execution | recovery observer, at admission | derived from `(trace, execution)` | none (root) |
| `execution.resume` | execution | recovery observer, when a pass releases its claim | derived from `(trace, execution, revision at pass start)` | root |
| `step.attempt` | step | recovery observer, when an attempt gets an outcome | derived from `(trace, step task, attempt number)` | the pass |
| `step.reconcile` | step | recovery observer, when an uncertain attempt is resolved | derived | the attempt |
| `step.blocked` / `step.failed` / `step.cancelled` | step | recovery observer, for outcomes decided without a dispatch | derived | the pass |
| `execution.cancel_requested` | event | recovery observer | derived | root |
| `a2a.dispatch` | a2a | `Orchestrator.dispatch` (send, reconcile, cancel) | random | the attempt |
| `api.request` | api | HTTP host | random | root of the execution it acted on, if any |
| `tool.invoke` | tool | `TracedToolProvider` | random | `context.metadata["parent_span_id"]` if set |
| `model.invoke` | model | `TracedModelProvider` | random | same |
| `event` | event | `TracingTelemetry` (harness `TelemetryProvider`) | random | same |

### Resume lineage

Execution and step spans are computed from the **committed** `ExecutionRecord`
(the `before`/`after` pair of each successful save), not from in-process state:

- IDs are derived from persisted identifiers, so a worker that resumes after a
  restart, in another process, emits the same span IDs for the same
  transitions. The trace continues; it does not fork.
- Attempt timing is the persisted `started_at` / `finished_at`.
- A retry is a new `step.attempt` (attempt 2, 3, …) of the same step task.
- An attempt whose outcome was unknown is one `step.attempt` with status
  `uncertain`; when a later worker learns the outcome it adds a `step.reconcile`
  child. Nothing is re-dispatched to produce it.
- Sinks must be idempotent by `span_id`: redelivery of a transition is the same
  span.

The only in-process value is the start time of a resume pass. A pass that
crashes emits no `execution.resume` span; its attempts are still reported by
the worker that picks the execution up.

Spans describe what was committed. The observer runs after the write and cannot
change or fail it; `RecoveryService.observer_failures` and `Tracer.dropped`
count telemetry that could not be produced.

## What a span may contain

`Span` has identifiers, timestamps, `status` (`ok` | `error` | `uncertain` |
`cancelled`), an `error_code`, and `attributes`.

- `attributes` is an **allowlist** (`ATTRIBUTE_KEYS`): operation, HTTP status,
  capability, agent ID, step ID, attempt number, outcome/state, remote task and
  call IDs, tool name, model role, plan ID, step count, revision. Values are
  scalars; strings are cut at 256 characters. Unknown keys are dropped.
- `error_code` must look like a code. Error **messages** are never recorded.
- There is no field for prompts, tool arguments, model or tool output, agent
  endpoints, credentials, principals or claim tokens, and the instrumentation
  never reads them.

## Structured logs

- `SpanLogSink` writes one JSON line per span to the `ai_dlc.trace` logger, with
  `trace_id`, `span_id`, `parent_span_id`, `correlation_id`, `request_id`,
  `initiative_id`, `execution_id`, `task_id`, `status`, `error_code`,
  `duration_ms`. Error spans log at WARNING.
- `GatewayLogSink` implements the existing `GatewayTelemetrySink`: one line per
  Gateway action with `correlation_id`, `initiative_id`, tool, outcome and
  latency. The Gateway does not know the trace ID; its lines join the trace
  through `correlation_id`.
- `log_event` is the helper for other application log lines; it passes only
  identifiers, codes and allowlisted attributes.

## UI-facing trace contract (for Epic 10)

Operation `task.trace` on `POST /invocations`:

```json
{"operation": "task.trace",
 "request": {"initiative_id": "…", "workspace_id": "…", "task_id": "…",
             "limit": 25, "cursor": null}}
```

Response (`TraceView`, schema `1.0.0`):

```json
{"schema_version": "1.0.0",
 "trace_id": "…", "correlation_id": "<task_id>", "execution_id": "…",
 "task_id": "…", "execution_state": "succeeded",
 "spans": [{"schema_version": "1.0.0", "trace_id": "…", "span_id": "16 hex",
            "parent_span_id": "16 hex | null", "name": "step.attempt",
            "kind": "step", "start": "RFC 3339", "end": "RFC 3339",
            "status": "ok", "error_code": null, "initiative_id": "…",
            "correlation_id": "…", "request_id": "…", "execution_id": "…",
            "task_id": "…", "attributes": {"step_id": "inspect", "attempt": 1}}],
 "next_cursor": null}
```

Rules the UI can rely on:

- Spans are ordered by `start`. Spans with the same `start` have no defined
  order; build the tree from `parent_span_id`.
- A parent may be absent from a page, or not yet emitted. Render such spans at
  the root.
- `span_id` is stable; a refreshed page replaces spans by ID.
- `status: "uncertain"` means the outcome of remote work is not known. It is not
  a failure.
- New span names and attribute keys may be added within schema `1.0.0`; unknown
  ones must be ignored.
- Errors: `403 authorization_failed`, `404 task_not_found` /
  `workspace_not_found`, `409 execution_required`, `503 trace_storage_failed`.

### Trace retrieval

Only the task's creator may read its trace. The service resolves
`task → execution → trace_id` itself and reads the trace partition of the
task's own initiative; a caller never supplies a trace ID.

No frontend is implemented here.

## Storage and export

`DynamoDbTraceStore` keeps spans in `INIT#<initiative>#TRACE#<trace>` with a
30 day TTL, for the workspace trace view. It is a `SpanSink`; add others through
`build_operational_state(span_sinks=[...])`, for example `SpanLogSink()` or an
exporter to X-Ray / OpenTelemetry.

## Limitations

- No OpenTelemetry SDK or exporter is included, and W3C `traceparent` is not
  emitted or accepted. An exporter is a `SpanSink`.
- `TracedToolProvider`, `TracedModelProvider` and `TracingTelemetry` live in the
  platform package. They are **not** part of the `ai-dlc-agent-harness` SDK
  wheel. An agent built only on the SDK propagates the identifiers (the harness
  does that) but emits spans only if it supplies its own `TelemetryProvider`.
  Agent-side spans join a task's trace when they are written to a sink the
  platform reads; nothing here collects spans from remotely hosted agents.
- Agent-side spans have no parent unless the agent host puts `parent_span_id`
  in `AgentContext.metadata`; they join by `trace_id` and `task_id`.
- Trace-store writes are best effort and add one DynamoDB write per span.
