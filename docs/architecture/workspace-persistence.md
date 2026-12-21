# Workspace persistence service (AIDLC-61)

`WorkspaceService` (`ai_dlc.application.workspace.service`) is the authorized
application boundary for workspaces, sessions and task history. It persists
through the `WorkspaceRepository` port; `DynamoDbWorkspaceRepository`
(`ai_dlc.adapters.workspace.dynamodb`) implements that port on the operational
table defined in [the state model](operational-state-model.md). Nothing in
this path imports or reaches the pgvector knowledge store.

## Operations

| Operation | Service method | Who |
| --- | --- | --- |
| `workspace.create` | `create` | member with a capability grant or initiative policy management permission |
| `workspace.list` | `list` (`scope` `mine` or `initiative`, `status`) | member |
| `workspace.open` | `open` → workspace + first page of tasks and sessions | owner, or member if shared |
| `workspace.update` | `update` (name, description, visibility) | owner |
| `workspace.archive` | `archive` | owner, or initiative administrator for a shared workspace |
| `session.start` / `session.end` / `session.append_event` | sessions | session principal |
| `session.list` / `session.events` | history queries | anyone who can open the workspace |
| `task.create` | `create_task` | member with a capability grant who can open the workspace |
| `task.get` / `task.list` | task history queries | anyone who can open the workspace |
| `task.link_approval` / `task.approvals` | approval relationships | task creator / reader |

The same names are strict operation envelopes on the authenticated
`POST /invocations` host (`ai_dlc.adapters.orchestrator.operations`):

```json
{"operation":"workspace.create","request":{"initiative_id":"travel-platform","name":"Checkout latency"}}
```

Unknown fields are rejected. A host without a configured `workspaces`
dependency answers `503 workspaces_not_configured`.

## Authorization

Access follows the conventions already used by planning and recovery:

1. The principal is the authenticated caller. No request field names an
   owner, a role or a permission.
2. Every call re-resolves the trusted context through
   `GatewayContextResolver`: the initiative must be registered and active, and
   the principal must hold an enabled membership. Failure is
   `authorization_failed` and reveals nothing else.
3. The workspace is then read *inside that initiative's partition*. A
   workspace that belongs to another initiative, or a private workspace owned
   by someone else, is `workspace_not_found` — the same answer as a missing ID.
4. Ownership is the `(provider, subject_id)` pair.
5. Administrative archive uses the audited
   `AuthorizationService.require(AdminAction(INITIATIVE_POLICY_MANAGE))`.

Visibility is `private` (owner only, the default) or `initiative` (readable by
every member). Private workspaces are written only to the owner index
partition and shared ones also to the shared partition, both keyed by status.

Those indexes are eventually consistent, so a listing treats index rows as
**candidates only**. After a workspace is made private, archived or deleted,
the index can briefly still return its old entry and old document. For every
candidate the repository re-reads the base-table record with a strongly
consistent read and returns that record only if its initiative, visibility
(or owner) and status still match the listing. The index's copy of the
document is never returned, and if a base read fails the listing fails with
`workspace_storage_failed` rather than falling back to it. The service applies
the same visibility rule again to whatever the repository returns.

Consequences for callers:

- A page may hold fewer than `limit` items, or none, and still carry
  `next_cursor`. The repository refills from the index up to four rounds per
  call; follow the cursor until it is absent.
- The cursor always sits just past the last candidate examined, so filtered
  candidates cause no skipped or repeated workspaces.
- A listing costs one consistent `GetItem` per candidate in addition to the
  index query.
- A workspace that just became shared can be missing from the shared listing
  until the index catches up. That delay is not hidden; only the opposite
  direction (showing something no longer shared) is prevented.

## Stale writes

Workspaces, sessions and tasks carry a `revision`. Updates require
`expected_revision`; the service rejects an obvious mismatch early and the
repository always writes with `attribute_exists(pk) AND revision = :expected`,
so two writers that read the same revision cannot both win. The loser gets
`stale_revision` (HTTP 409). Creation uses `attribute_not_exists(pk)`. Session
events commit the event and the advanced session sequence in one transaction,
so sequences have no gaps or duplicates; a losing appender re-reads and retries
a bounded number of times.

## Pagination

Collection reads take `limit` (1–100, default 25) and an opaque `cursor`, and
return `next_cursor`. A cursor is bound to the partition and index it was
issued for; any other use is `invalid_cursor`. Index listings are eventually
consistent (see the state model).

## Stable relationships

- task → session: `session_id`, validated to exist in the same workspace.
- task → plan / execution: write-once IDs on the task, set by AIDLC-62.
- execution → task: `TASKREF` item in the execution partition.
- task → approval: link item; the approval must exist in the injected
  `ApprovalRepository` and belong to the same initiative.
- workspace / task → artifact: link items written by the artifact registry.

Tasks pin the initiative revision observed at creation. It is recorded, never
rewritten, and never used as a grant.

## Composition

```python
from ai_dlc.composition.operational import build_operational_state

state = build_operational_state(
    dynamodb_client=boto3.client("dynamodb"),  # supplied by the deployment
    table_name=os.environ["AIDLC_OPERATIONAL_TABLE"],
    contexts=contexts,  # same instances planning and dispatch use
    authorization=authorization,
    approvals=approval_repository,
)
Dependencies(authentication, orchestrator, planning, recovery=..., workspaces=state.workspaces)
```

The adapter has no AWS SDK dependency: any object with `put_item`, `get_item`,
`query` and `transact_write_items` works. `LocalDynamoDbClient`
(`ai_dlc.adapters.dynamodb.local`) is an in-process, non-durable double for
tests and local development. It enforces key schema, conditions, transaction
atomicity and the 400 KB / 100-item / 4 MB / 1 MB limits; it does not model
index propagation delay, throttling, TTL or IAM. Tests against it prove adapter
logic, not AWS provisioning.

## Failure behaviour

Storage errors surface as `workspace_storage_failed` (HTTP 503) with no
provider detail. A stored document that no longer validates is treated as a
storage failure, not a partially trusted record.
