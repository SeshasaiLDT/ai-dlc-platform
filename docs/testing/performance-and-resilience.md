# Performance, Load and Resilience

Status: Workloads and objectives implemented; **local results only** (AIDLC-89, AIDLC-90). No staging measurement exists. AgentCore scaling and isolation, real model latency, and real connector behaviour can only be measured in an authorized staging run.

## Two kinds of result

| | Local | Staging |
| --- | --- | --- |
| What runs | The deployed composition in one process: API Gateway events into the Lambda adapter, control plane, five capability hosts over A2A | The deployed environment |
| Doubles | DynamoDB, S3, Secrets Manager, Bedrock (model and embeddings), PostgreSQL, and the network between components | None |
| What it shows | The platform's own overhead and its behaviour under failure | Capacity, latency, scaling and isolation as users will see them |
| What it cannot show | Model latency, cold starts, AgentCore concurrency limits, database performance, network effects | Failure injection without an operator |
| Runs | In CI on every change, as a regression gate | By hand, with authorization |

Local numbers must never be quoted as capacity. A local p95 of 17 ms for a task means the platform adds about that much; a real task takes as long as its model calls.

## Objectives

`configs/slo/platform-slo.yaml` holds every objective with a `local` budget and a `staging` target. The staging targets are proposals until the platform owner agrees them (decision D-6 in the [threat model](../security/threat-model.md)).

| Objective | Local budget | Staging target (proposed) |
| --- | --- | --- |
| API reads (`initiative.list`, `task.status`) | p95 100 ms | p95 800 ms, p99 2 s, errors below 0.1% |
| `task.resume` acknowledgement | p95 150 ms | p95 1.5 s |
| One-step task, resume to completed | p95 1 s | p95 90 s, 98% success |
| Concurrent tasks | 24 tasks over 4 environments, all succeed, no cross-task data | 20 tasks, 98% succeed, no cross-task data |
| Agent failure isolation | Unaffected capability 100% success; affected 100% reported failed | Unaffected 98% |
| Slow model | Reads p95 250 ms while a 150 ms delay is injected per model call | Reads p95 800 ms |
| Dependency outage | Bounded, no false success, recovers | No false success, recovers |
| Persistence across restarts | No task lost | No task lost |
| Cancellation | No model call after cancel | No model call after cancel |
| Resume | No finished step repeated; no uncertain step sent again | Same |

## Run it

```sh
# Local: every workload, with a report
PYTHONPATH=src:tests python -m performance --output performance-local.json

# Local: the gate CI runs
pytest -q tests/performance

# Staging: real requests, real agent work, real model spend. Authorization required.
AIDLC_LOAD_TOKEN=<a signed-in user's access token> PYTHONPATH=src:tests \
  python -m performance --target staging --url https://<console host> \
  --initiative <initiative id> --tasks 20 --concurrency 5 --build <deployed SHA> \
  --output performance-staging.json
```

The report records its target, what was doubled, each objective with the observed value, and whether it was met. An objective that was not measured in a run is reported as not measured, never as passed.

## Local results

Recorded in `docs/testing/results/local-baseline.json`. Apple silicon laptop, Python 3.12, 10 December 2026, on this branch. Every local objective was met.

| Workload | Result |
| --- | --- |
| API reads, 200 requests | p50 0.6 ms, p95 0.6 ms, no errors |
| `task.resume` hand-off, 30 tasks | p95 0.7 ms; zero model calls before the hand-off |
| One-step task to completion, 30 tasks | p50 14 ms, p95 17 ms, all completed |
| Concurrency, 24 tasks on 4 execution environments | All completed, about 78 tasks per second, no cross-task data |
| All five agent hosts | Investigation, change impact and code analysis complete; implementation and verification fail closed (no Git source, no recorded provenance) |
| Agent failure isolation, 8 + 8 tasks | Investigation 100% completed while every change-impact task was reported failed; none falsely succeeded |
| Slow model (150 ms per call), 6 tasks on 3 environments | All completed; reads made during the drives p95 32 ms |
| Model, database and secret-store outage | Each task reported failed with no evidence, in at most 235 ms; the next task after recovery completed with evidence |
| Persistence, 6 tasks | All visible and completed after every execution environment was replaced |
| Cancellation, 10 tasks with a drive already queued | All cancelled; zero model calls afterwards; cancel p95 2 ms |
| Resume | A plan stopped by a failing second agent kept its first step; an abruptly lost environment left the step `uncertain`, and resuming did not send it again |

## What the local results establish

- **Failures are isolated by capability.** A failing agent does not affect tasks for another.
- **Long-running behaviour matches the task-state design.** Work is admitted, persisted and driven separately; state survives the loss of every execution environment; an interrupted step is left `uncertain` and is never re-dispatched automatically.
- **Dependency failure is reported, bounded and recoverable.** No outage produced a successful-looking result.
- **The control plane's overhead is small** next to any real model call.

## Bottlenecks and capacity: what is known and what is not

Known from the design and local runs:

| Constraint | Effect | Change if it binds |
| --- | --- | --- |
| Lambda's 15-minute limit on a detached drive | A plan needing longer leaves a step `uncertain` | Move the control plane to ECS/Fargate, or drive one step per invocation |
| Lambda asynchronous invoke has no back-pressure of ours | A burst of resumes becomes a burst of concurrent drives and model calls | Reserved concurrency on the function; SQS in front if ordering or buffering is needed |
| Health is probed per execution environment, at most once a minute | An agent that fails is still dispatched to for up to a minute; each cold start probes all five | Share health in DynamoDB |
| Model governance ledger is in memory per agent runtime | Budgets and quotas are per container, not global | A durable ledger (integration dependency I-4) |
| One database connection per retrieval | Connection set-up on every query | A pool per agent process, or RDS Proxy |
| Seed is read at cold start | Membership changes need new execution environments | A durable membership store (I-4) |

Not known until staging:

- AgentCore concurrent-session limits and cold-start time for this image.
- Whether sessions of different users are isolated at the runtime level as documented.
- Bedrock throughput at the account's quota for the chosen models.
- Retrieval latency and recall on a populated shared index with `hnsw.iterative_scan`.
- End-to-end latency through CloudFront and API Gateway.

No capacity change is recommended yet: there is nothing measured to base one on.

## Closing the staging gap

Run the exercises in [runbooks](../operations/runbooks.md#resilience-exercises-for-staging), record each result here with the build identity and date, and replace "proposed" above with what was agreed.
