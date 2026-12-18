# Workspace and task operational state model (AIDLC-60)

Status: design implemented by AIDLC-61, AIDLC-62, AIDLC-63 and AIDLC-66.

[ADR-006](../adr/ADR-006-data-persistence.md) makes DynamoDB the operational
system of record. This document defines the entities, the access patterns they
are designed from, and the single-table key schema that the adapters in
`ai_dlc.adapters.dynamodb` implement. PostgreSQL + pgvector is **not** part of
this boundary; see [knowledge topology](knowledge-topology.md).

The model does not introduce a second execution engine. `TaskPlan`
(AIDLC-55) and `ExecutionRecord` (AIDLC-57) remain the planning and recovery
contracts. This model stores them in shared operational storage and adds the
workspace, session, task, artifact, approval-link and audit records around them.

## Entities

| Entity | Identity | Mutability | Owner of the contract |
| --- | --- | --- | --- |
| Workspace | `workspace_id` | Revisioned (`revision`), archived not deleted | `ai_dlc.application.workspace` |
| Session (conversation) | `session_id` | Revisioned; events append-only | `ai_dlc.application.workspace` |
| Session event | `(session_id, sequence)` | Immutable | `ai_dlc.application.workspace` |
| Task | `task_id` | Revisioned; links are write-once | `ai_dlc.application.workspace` |
| Accepted plan | `plan_id` | Immutable | `ai_dlc.application.planning` (existing) |
| Plan step | `(plan_id, step_id)` | Immutable, stored inside the plan | existing |
| Execution | `execution_id` | Revisioned, lease fenced | `ai_dlc.application.workflow` (existing) |
| Checkpoint | `(execution_id, step index)` | Step item; successes immutable | existing `DurableStep` |
| Agent execution | `(execution_id, step, attempt number)` | Append-only attempts | existing `Attempt` |
| Tool call | audit event + trace span | Immutable | AIDLC-64 / AIDLC-66 |
| Artifact metadata | `artifact_id` | Immutable after publication | `ai_dlc.application.artifacts` |
| Artifact approval | `artifact_id` | Write-once | `ai_dlc.application.artifacts` |
| Approval relationship | `(task_id, approval_id)` | Write-once link | `ai_dlc.application.workspace` |
| Audit event | `event_id` | Append-only | `ai_dlc.application.audit` |

A **task** is the user-visible unit of work inside a workspace. It owns at most
one accepted plan and one execution. The step-level `task_id` that AIDLC-57
derives as `uuid5(execution_id/step_id)` is the *delegation* task identity sent
to agents; it is unchanged and is not the workspace task. The workspace task
references the execution by `execution_id`; the execution carries a `TASKREF`
item pointing back. Neither identity is rewritten.

A **checkpoint** is the persisted step item. There is no separate checkpoint
entity: every `RecoveryService` save commits the step state, attempt history
and result before dispatch and before dependants may run, so the latest
committed step items *are* the resume point.

A **tool call** has no mutable operational record. A governed tool invocation
produces an audit event (who, what, target, result) and a trace span (latency,
error code), both carrying the execution lineage. Arguments and results are not
stored in operational state.

## Initiative isolation

Every partition key begins with `INIT#<initiative_id>#`. There is no key,
index partition, lookup or relationship that can be addressed without the
initiative ID:

- Repositories take `initiative_id` on every read, so an ID that belongs to
  another initiative is simply absent (`*_not_found`), never "found then
  refused".
- Relationships (task → plan, task → execution, artifact → predecessor,
  task → approval) are stored only inside one initiative's partitions and are
  validated against the same initiative when created.
- GSI partition keys repeat the initiative prefix. No query spans initiatives.
- Pagination cursors are bound to the partition they were issued for; a cursor
  replayed against another partition is rejected as `invalid_cursor`.
- Identifier components are percent-escaped (`#`, `%`) so a crafted principal
  or key value cannot forge a key boundary.

Platform-level audit events that have no initiative use the reserved
`PLATFORM#` prefix and are readable only through platform authorization.

## Initiative and configuration revisions

| Where | Field | Meaning |
| --- | --- | --- |
| Workspace | `initiative_revision` | Revision observed when the workspace was created. Informational. |
| Task | `initiative_revision` | Revision under which the task was admitted. **Pinned**: never rewritten. |
| Task | `plan_initiative_revision` | Revision in force when the plan was accepted and linked. Pinned. |
| Task | `execution_initiative_revision` | Revision in force at execution admission. Pinned. |
| Artifact | `initiative_revision` | Revision in force when the artifact was registered. Pinned. |
| Audit event | `initiative_revision` | Revision in force for the audited action, when known. |
| Approval (existing) | `initiative_revision` | Existing AIDLC-29 behaviour, unchanged. |

"Pinned" means recorded for reproducibility and audit. It is **not** a
permission lease: every dispatch, resume and read re-resolves the current
active initiative, membership and grants, exactly as AIDLC-56/57 already do.
A task admitted under revision 4 that resumes under revision 6 runs with
revision 6 authorization and keeps reporting that it was admitted under 4.

## Access patterns

| # | Access pattern | Operation |
| --- | --- | --- |
| 1 | Get workspace by ID | `GetItem` base table, consistent |
| 2 | List my workspaces in an initiative by status, newest first | `Query` GSI2 |
| 3 | List initiative-visible workspaces by status, newest first | `Query` GSI1 |
| 4 | Create / rename / archive workspace, rejecting stale revisions | conditional `TransactWriteItems` |
| 5 | List sessions in a workspace, newest first | `Query` base, `SESSION#` prefix |
| 6 | Append / page session events in order | conditional transaction; `Query` `SESSEVT#<session>#` |
| 7 | List tasks (task history) in a workspace, newest first | `Query` base, `TASK#` prefix |
| 8 | Get task by ID | `GetItem` base, consistent |
| 9 | Link plan / execution / approval to a task exactly once | conditional `TransactWriteItems` |
| 10 | Find the task for an execution | `GetItem` `TASKREF` in the execution partition |
| 11 | Accept a plan idempotently per owner + request ID | transaction with a uniqueness marker |
| 12 | Load an accepted plan | `GetItem`, consistent |
| 13 | Admit an execution idempotently per owner + idempotency key | transaction with a uniqueness marker |
| 14 | Load an execution with all step checkpoints | `Query` base partition, consistent |
| 15 | Claim / heartbeat / save / cancel with revision fencing | conditional write or transaction on `META` |
| 16 | List executions needing a worker (queued, failed, partial, uncertain) | `Query` GSI1 |
| 17 | Get artifact metadata by ID | `GetItem`, consistent |
| 18 | List artifacts of a workspace or of one task | `Query` base, `ARTIFACT#` / `TASKART#<task>#` |
| 19 | Walk artifact predecessors / successors | `Query` `PRED#` / `SUCC#` in the artifact partition |
| 20 | Publish an artifact and its edges atomically | conditional `TransactWriteItems` |
| 20a | Find unfinished (`pending`) artifact publications of an initiative | `Query` GSI1 `INIT#i#ARTPENDING`, sparse |
| 21 | Append an audit event, optionally with the action it audits | conditional put or same transaction |
| 22 | Read audit events of an initiative for a day, in time order | `Query` base, day partition |
| 23 | Read audit events about one target | `Query` GSI2 |
| 24 | List approvals linked to a task | `Query` base, `APPROVAL#` prefix |

## DynamoDB table

One table (`table_definition()` in `ai_dlc.adapters.dynamodb.schema`), on-demand
billing, partition key `pk` (S), sort key `sk` (S), two overloaded sparse GSIs
projecting all attributes:

- **GSI1** `gsi1pk` / `gsi1sk` — collection listings inside one initiative.
- **GSI2** `gsi2pk` / `gsi2sk` — owner- and target-scoped listings.

Every item also carries `entity`, `initiative_id`, and a JSON `doc` string
holding the validated contract model. Attributes used by conditions or keys
(`revision`, `status`, `claim_token`, …) are duplicated as scalars.

| Entity | `pk` | `sk` | GSI1 | GSI2 |
| --- | --- | --- | --- | --- |
| Workspace | `INIT#i#WS#w` | `META` | shared only: `INIT#i#WSSHARED#<status>` / `w` | `INIT#i#OWNER#<provider>#<principal>` / `WS#<status>#w` |
| Session | `INIT#i#WS#w` | `SESSION#s` | — | — |
| Session event | `INIT#i#WS#w` | `SESSEVT#s#<seq:012d>` | — | — |
| Task | `INIT#i#WS#w` | `TASK#t` | — | — |
| Task → approval link | `INIT#i#WS#w` | `APPROVAL#t#<approval_id>` | — | — |
| Workspace → artifact link | `INIT#i#WS#w` | `ARTIFACT#a` | — | — |
| Task → artifact link | `INIT#i#WS#w` | `TASKART#t#a` | — | — |
| Plan | `INIT#i#PLAN#p` | `META` | — | — |
| Plan uniqueness marker | `INIT#i#PLANREQ#<provider>#<principal>` | `<request_id>` | — | — |
| Execution header | `INIT#i#EXEC#e` | `META` | resumable only: `INIT#i#EXECSTATE#<state>` / `<updated_at>#e` | — |
| Execution step checkpoint | `INIT#i#EXEC#e` | `STEP#<index:03d>` | — | — |
| Execution → task reference | `INIT#i#EXEC#e` | `TASKREF` | — | — |
| Execution uniqueness marker | `INIT#i#EXECREQ#<provider>#<principal>` | `<idempotency_key>` | — | — |
| Artifact metadata | `INIT#i#ART#a` | `META` | `INIT#i#ARTPENDING` / `<created>#a` while `pending` only | — |
| Artifact predecessor edge | `INIT#i#ART#a` | `PRED#<predecessor>` | — | — |
| Artifact successor edge | `INIT#i#ART#<predecessor>` | `SUCC#a` | — | — |
| Artifact approval | `INIT#i#ART#a` | `APPROVAL` | — | — |
| Audit event | `INIT#i#AUDIT#<yyyymmdd>` | `<timestamp>#<event_id>` | — | `INIT#i#AUDITTARGET#<type>#<id>` / `<timestamp>#<event_id>` |

### Configuration

Present when `AIDLC_DEPLOY_CONFIGURATION_STORE=dynamodb`
([connections](connections.md#persistence)). These items are platform or initiative
*configuration*, not operational state, and share the table so one conditional-write and
backup story covers both. Platform items use the `PLATFORM#` prefix and never carry an
`initiative_id`, so no initiative-scoped query returns them.

| Entity | `pk` | `sk` | Write condition |
| --- | --- | --- | --- |
| Initiative (current) | `INIT#i#CONFIG` | `META` | `revision` equals the expected revision |
| Initiative configuration revision | `INIT#i#CONFIG` | `REV#<revision:012d>` | must not exist (immutable) |
| Initiative directory entry | `PLATFORM#INITIATIVES` | `INIT#i` | written with the initiative, in one transaction; onboarding adds the first administrator's membership items to the same transaction |
| Membership | `INIT#i#MEMBERS` | `MEMBER#<principal>` | `version` equals the expected version, or absent |
| Membership by principal | `PLATFORM#PRINCIPAL#<principal>` | `MEMBERSHIP#i` | written with the membership, in one transaction |
| Platform administrator | `PLATFORM#ADMINS` | `ADMIN#<principal>` | bootstrap subjects are configuration, not items |
| Connection | `PLATFORM#CONNECTIONS` | `CONN#<connection_id>` | `revision` equals the expected revision, or absent |
| Resource Binding | `PLATFORM#BINDINGS` | `BIND#<env>#i#<type>#<logical id>#` | `revision`, in a transaction with the guard |
| Binding guard | `PLATFORM#BINDINGS` | `GUARD` | `version` equals the version read before validating isolation |
| Model deployment | `PLATFORM#MODELS` | `MODEL#<deployment_id>` | `revision`, in a transaction with its audit item |
| Model registry audit event | `PLATFORM#MODELAUDIT` | `<timestamp>#<deployment_id>#<revision:012d>` | must not exist |
| Tool approval (current, versions, events) | `INIT#i#TOOLAPPROVAL#<approval>` | `META`, `VER#<version:012d>`, `EVT#<version:012d>` | a decision requires the current version and `pending` status; versions and events must not exist |
| Pending tool approvals | `INIT#i#TOOLAPPROVALPENDING` | `APPROVAL#<approval>` | deleted in the decision's transaction |
| Tool approval pointers (by ID, request key, principal) | `PLATFORM#TOOLAPPROVAL#...`, `PLATFORM#TOOLAPPROVALKEY#<sha256>`, `PLATFORM#PRINCIPAL#<principal>#TOOLAPPROVALS` | `META`, `REQUESTED#`/`DECIDED#<approval>` | pointers only: no approval content outside the initiative's partition |

Resource Bindings share one partition on purpose: the cross-initiative isolation rules are
checked against one consistent read, and the guard item makes "validate, then write" atomic
across writers. Platform audit events (connections, model deployments, onboarding) use the
audit keys above with the platform scope in place of `INIT#i`.

Workspace, session, task and artifact IDs are generated as 32-character,
lexicographically time-ordered identifiers (millisecond timestamp prefix plus
random suffix), so a sort-key prefix query returns chronological order without
a timestamp index and without a hot "latest" item.

### Pagination

Every collection read is a bounded `Query` with `Limit` (1–100, default 25) and
an opaque cursor. The cursor is the encoded `LastEvaluatedKey` plus the
partition it belongs to; it is validated before use. No operation scans the
table. Base-table collections are not filtered after the query.

Workspace listings read a global secondary index, which is eventually
consistent. Index rows are candidates: each is re-read from the base table
with a consistent read and returned only if its current initiative,
visibility/owner and status still match, so a stale index entry cannot reveal
a workspace that has become private or archived. Such a page can be shorter
than `Limit` while still returning a cursor; see
[workspace persistence](workspace-persistence.md).

### Consistency

Base-table point reads and same-partition queries use strongly consistent
reads; every invariant (revision checks, links, claims, idempotency) is
enforced by a condition on a base-table item, never by reading an index. GSIs
are eventually consistent. They are used only for listings, which may lag a
write by a short interval and must not be used to decide whether something
exists.

### Conditional writes and transactions

| Invariant | Mechanism |
| --- | --- |
| New entity ID is unused | `attribute_not_exists(pk)` |
| Stale workspace/session/task update is rejected | `revision = :expected` |
| A task links one plan / one execution once | `revision = :expected` on the task plus `attribute_not_exists` on the reference item, one transaction |
| Session event sequence has no gaps or duplicates | `Put` event `attribute_not_exists` + session `next_sequence = :n`, one transaction |
| Plan acceptance is idempotent per owner + request | `Put` plan + `Put` marker, both `attribute_not_exists`, one transaction |
| Execution admission is idempotent per owner + key | `Put` header + steps + marker, one transaction |
| Only the lease holder writes; stale workers are fenced | `revision = :r AND claim_token = :t` on the header, with all changed step items in the same transaction |
| Cancellation intent is never lost | conditional write on `revision`, retried on conflict after re-reading |
| Artifact publication is all-or-nothing in metadata | status `pending → published` + link + edge items, one transaction |
| Audit commits with the action it audits | audit `Put` joins the action's transaction |
| Audit events are never overwritten | `attribute_not_exists(pk)`; the adapter has no update or delete path |

Transactions never span a remote call (A2A, S3, model, tool). DynamoDB limits a
transaction to 100 items and 4 MB; the largest one here is execution admission
(1 header + ≤ 64 steps + 1 marker).

### Record-size limits

A DynamoDB item is limited to 400 KB. The SQLite adapters store one JSON
snapshot per plan or execution; that shape is not copied.

- **Plans** are bounded to 256 KiB by `PlanningRequest`, so a plan is one item.
- **Executions** are split into a small header item and one item per step.
  Attempt history is bounded (≤ 10 attempts per step by `RetryPolicy`).
- **Step outputs and evidence metadata** are produced by remote agents and are
  not bounded by the plan. A step payload up to 32 KiB is stored inline in the
  step item. A larger payload is written to the operational payload store
  (S3 in production, through an injected port) under a content-addressed key,
  and the step item keeps only `{key, sha256, size}`. The payload is written
  before the conditional step write; a failed step write leaves an unreferenced
  immutable object that an S3 lifecycle rule expires. On load the digest is
  verified; a missing or corrupt payload fails the read with
  `execution_storage_failed` rather than returning a partial record.
- A step payload above the configured hard cap (default 16 MiB) is rejected
  with `execution_storage_failed`; it is not truncated.
- **Session events** carry at most 8 KiB of text. Anything larger is an
  artifact, referenced by ID.
- **Artifact bodies** never enter operational records (AIDLC-63); metadata holds
  the digest, size and a logical store ID.
- **Audit details** are redacted and capped at 8 KiB (AIDLC-66).

## Long-running and resumable tasks

A task's lifetime is not tied to a process, request or lease:

- Admission, every attempt intent, the selected agent/endpoint, the remote task
  ID, the outcome and cancellation intent are separate committed writes.
- A fresh service instance reconstructs everything from the plan, the
  execution header and the step items.
- The workspace task shows a *projection* of the execution (`state`,
  `waiting_reason`, `execution_revision`). The execution record is
  authoritative; the projection is written with a monotonic
  `execution_revision` condition so a stale worker cannot move it backwards.

Task states map onto the existing execution states:

| Task state | Execution state / condition |
| --- | --- |
| `waiting` (`not_started`) | no execution linked yet |
| `waiting` (`approval_pending`) | no execution yet and a linked approval is pending |
| `waiting` (`queued`) | `queued` |
| `running` | `active` (a worker holds the lease) |
| `waiting` (`retry_backoff`) | `failed` / `partial` with a step whose retry is still permitted now (deadline, attempts, delegation budget, policy; see [durable task execution](durable-task-execution.md)) |
| `waiting` (`reconciliation_required`) | `uncertain` |
| `waiting` (`cancellation_pending`) | cancellation requested, not yet terminal |
| `failed` | `failed` / `partial` with no retry-eligible step |
| `cancelled` | `cancelled` |
| `completed` | `succeeded` |

## Concurrency

- Optimistic concurrency everywhere: a `revision` attribute, incremented on
  every write and checked by condition.
- Execution workers are additionally fenced by a random claim token and a
  bounded lease, as in AIDLC-57. DynamoDB conditions replace the SQLite
  `BEGIN IMMEDIATE` transaction; the validated transition rules are the same
  code (`ai_dlc.application.workflow.recovery_rules`).
- Clocks are supplied by the application services and must be synchronised
  UTC. Lease expiry is evidence that a worker lost its claim, not that remote
  work stopped.

## Retention

| Data | Default | Control |
| --- | --- | --- |
| Workspaces, tasks, plans, executions | Retained; archive is a status | Organisational policy; no automatic expiry |
| Uniqueness markers | Retained with the entity | Removing one re-opens the idempotency key |
| Session events | Optional `expires_at` TTL when a retention period is configured | DynamoDB TTL on `expires_at` |
| Offloaded step payloads | Life of the execution | S3 lifecycle on the payload prefix |
| Audit events | No TTL is ever written | Table/export retention, see [audit trail](audit-trail.md) |

TTL deletion is eventual and is not an access control.

## Migration

- Items carry `schema_version` inside `doc`; models are validated on every
  read, so an incompatible stored shape fails closed.
- Existing SQLite plan/execution files are local/test storage. There is no
  production SQLite data to migrate. A deployment that used SQLite on a shared
  filesystem must drain executions to a terminal state before switching the
  repositories; execution IDs and plan IDs are preserved if records are copied
  with `create`/`accept`, but in-flight leases are not transferable.
- Adding an access pattern means adding a GSI or a new item type, not rewriting
  keys. Key formats above are a compatibility contract.
- `ExecutionRepository` and `PlanRepository` gained an optional
  `initiative_id` argument. The SQLite adapters accept and verify it; the
  DynamoDB adapters require it.

## Out of scope

Provisioning the table, IAM policies, backups (PITR), encryption keys and the
resume scheduler are deployment work. `infrastructure/dynamodb/` contains the
generated table definition only; nothing in this repository creates AWS
resources.
