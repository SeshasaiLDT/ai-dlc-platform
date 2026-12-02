# Durable task execution state (AIDLC-62)

AIDLC-57 built durable recovery on local SQLite. This story moves the same
contracts onto shared operational storage and connects them to workspace
tasks. It adds **no** execution engine, recovery state machine or task identity:
`RecoveryService`, `ExecutionRecord`, `Attempt`, `RetryPolicy`, claims, leases,
revisions and cancellation are the AIDLC-57 ones.

## What changed

| Piece | Change |
| --- | --- |
| `workflow/recovery_rules.py` | The transition rules that lived inside the SQLite adapter, moved verbatim so every adapter applies identical rules. |
| `ExecutionRepository`, `PlanRepository` | `get`/`claim`/`cancel` take `initiative_id`. `RecoveryService` and `PlanningService` always pass it. |
| `RecoveryService.status`, `PlanningService.load_for_execution` | Membership of the *requested* initiative is resolved before any read, so the answer (`authorization_failed`) does not depend on how an adapter partitions records. |
| `adapters/workflow/dynamodb.py` | `DynamoDbExecutionRepository`: shared durable execution state. |
| `adapters/planning/dynamodb.py` | `DynamoDbPlanRepository`: immutable accepted plans on the same table, so production execution does not depend on process-local or ephemeral plan storage. |
| `adapters/s3/objects.py` | `S3ExecutionPayloadStore` for step payloads too large for an item. |
| `workspace/execution.py` | `TaskExecutionService`: links a workspace task to its plan and execution and projects execution state onto the task. |

The SQLite adapters remain for local tests. They are keyed by ID and ignore
the `initiative_id` hint; the services enforce the match. SQLite on a
container filesystem is **not** shared persistence for independently hosted
AgentCore services and must not be deployed as such.

## State representation

`running`, `waiting`, `failed`, `cancelled` and `completed` are the task-level
states. They are derived from the existing execution states by
`derive_task_state` (table in [the state model](operational-state-model.md));
the execution states themselves are unchanged. `waiting` always carries a
reason: `not_started`, `queued`, `retry_backoff`, `reconciliation_required`,
`cancellation_pending` or `approval_pending`.

The task's `state` is a projection. `project()` writes it with two conditions:
the task `revision` matches, and the stored `execution_revision` is not newer
than the one being written. A slow worker therefore cannot move a task
backwards. `completed` and `cancelled` are terminal for the projection.

### When a failed execution is still "waiting for retry"

A finished attempt records `retry_eligible` and `retry_at`. That is history:
it says a retry was allowed when the attempt ended. A task is
`waiting`/`retry_backoff` only while another attempt is **still permitted
now**, decided by `recovery_rules.retry_decision` — the same function
`RecoveryService.resume` uses before dispatching a retry, so the projection
and dispatch cannot disagree. A retry is permitted only if all hold:

- the last attempt was retry-eligible and, for `remote_execution_failed`, the
  capability is retry-safe in the policy in force now;
- the effective deadline has not passed, and the backoff ends before it. The
  effective deadline is the stored deadline tightened by the current
  `execution_seconds`;
- attempts used are below the smaller of the stored and current `max_attempts`;
- delegations used are below the smaller of the plan's and the current
  `max_delegations`.

The tighter of stored and current policy always wins; a looser current policy
cannot extend an admitted execution. Otherwise the task is `failed`.

Because the answer depends on the clock, `project()` also rewrites the task
when the execution revision is unchanged but the derived state differs. A
status read after the deadline therefore reports `failed` without a resume,
through any service instance, and a reader of a shared workspace whose stored
projection says `retry_backoff` gets it refreshed too (still without
execution detail). The clock, retry policy and planning limits are the
injected ones `RecoveryService` and `PlanningService` use.

An `uncertain` step is never reported as failed or cancelled because a local
deadline passed. It stays `waiting`/`reconciliation_required` until a resume
obtains the remote outcome.

Limit: the stored projection only changes when someone reads or resumes the
task. A task nobody looks at keeps its last stored reason; there is no
background sweeper.

### Validated transitions

Execution and step transitions are validated by `recovery_rules.save_change`
on every save, for every adapter: allowed state edges, immutable identity and
lineage fields, append-only attempt history, and immutable successful results.
An illegal or stale write is `execution_conflict`.

## DynamoDB execution adapter

- **Layout**: header item (`META`) + one item per step (`STEP#nnn`) + an
  idempotency marker. No whole-record snapshot.
- **Admission** is one transaction: header, steps and marker, all
  `attribute_not_exists`. A repeat with the same owner and key returns the
  original execution; the same key with another plan is `execution_conflict`.
- **Claim / heartbeat / cancel** read consistently, apply the rule, and write
  the header with `revision = :read`. A lost race re-reads and re-decides;
  cancellation retries harder so intent is not lost to a heartbeat.
- **Save** commits the header (`revision = :read AND claim_token = :token`) and
  every changed step item in one transaction. A stale worker, an expired lease
  or a concurrent cancel makes the whole transaction fail.
- **Persist before dispatch**: unchanged from AIDLC-57 — attempt intent, the
  selected agent/endpoint, the remote task ID and the outcome are separate
  committed saves; dependants run only after the upstream success is stored.
- **Large outputs**: payloads over 32 KiB are written to the payload store under
  `<initiative>/<execution>/<step>/<sha256>` *before* the item write, and the
  item keeps the key, digest and size. Reads verify the digest; a missing or
  corrupt payload is `execution_storage_failed`. Payloads over 16 MiB are
  rejected, not truncated.
- **Worker discovery**: `list_by_state(initiative_id, state)` pages the sparse
  GSI1 worker index. It is eventually consistent; the claim decides.

Transactions never include a remote call.

## Guarantees preserved

Atomic admission, owner-scoped idempotency, revision fencing, bounded claims,
cancellation intent, immutable accepted plans, and no automatic redispatch of
uncertain remote work all hold on DynamoDB. They are verified by running the
*unchanged* Epic 7 recovery, planning and conformance test functions against
the DynamoDB adapters (`tests/test_durable_execution_dynamodb.py`).

Not claimed: exactly-once remote effects. A step whose outcome is unknown stays
`uncertain` until a later resume reconciles it through the remote task ID.

## Task operations

| Operation | Behaviour |
| --- | --- |
| `task.submit_plan` | `PlanningService.accept` with `request_id = correlation_id = task_id`, then a write-once link. Identical resubmission is idempotent; a different plan is `plan_conflict`. |
| `task.start` | `RecoveryService.start` with idempotency key `task.<task_id>`, then one transaction linking the task and writing the execution's `TASKREF`. If the link write is lost, repeating `start` reaches the same execution and links it. Nothing can be resumed through a task until the link is committed. |
| `task.resume` | One bounded `RecoveryService.resume` pass. If another worker holds the lease, the persisted state is returned instead of competing. |
| `task.cancel` | `RecoveryService.cancel`. |
| `task.status` | Owner: task + execution (no claim token, no endpoint addresses). Other readers of a shared workspace: the task projection only. |

Only the task's creator may submit, start, resume or cancel. Authorization is
re-resolved on every call; a revoked capability stops new dispatch even for an
already accepted plan.

## Scheduling

Resume is still an awaited, bounded entry point. An external scheduler must
call `task.resume` (or `resume_execution`) at `retry_at` and after an abandoned
lease expires. `list_by_state` lets that scheduler find work; the scheduler
itself, its queue and its IAM role are not provided here.

## Composition

`build_operational_state(...)` in `ai_dlc.composition.operational` returns
`workspaces`, `planning`, `recovery` and `tasks` wired to
`DynamoDbPlanRepository`, `DynamoDbExecutionRepository` and
`S3ExecutionPayloadStore`. Pass `planning`, `recovery`, `workspaces` and `tasks`
to the host `Dependencies`.
