# Audit trail (AIDLC-66)

Code: `ai_dlc.application.audit` (events, redaction, trail, reader, bridges),
`ai_dlc.adapters.audit.dynamodb` (store).

## What it is, and what it is not

The trail is **append-only through the application**:

- `AuditStore` has `append`, `list_day` and `list_target`. No class in the
  package has an update, delete or amend method.
- Every write is conditional on the item not existing
  (`attribute_not_exists(pk)`), so an existing event cannot be overwritten.
- `AuditEvent` is a frozen value. The only host operation is the read
  `audit.list`.

It is **not tamper-proof storage**. Anyone holding `dynamodb:PutItem`,
`UpdateItem`, `DeleteItem` or `BatchWriteItem` on the table can alter or remove
events outside the application, and nothing here detects that (events are not
hash-chained or signed). Protection against that is infrastructure the
deployment must provide; see [Storage controls](#storage-controls-not-provisioned-here).

## Event

| Field | Meaning |
| --- | --- |
| `event_id`, `occurred_at` | Identity and UTC time |
| `actor` | `type` (`user`, `agent`, `service`, `system`), `id`, `provider` |
| `action` | Dotted name, e.g. `workspace.archived`, `step.attempt.failed` |
| `target_type`, `target_id` | What was acted on |
| `initiative_id` | `None` only for platform-level events |
| `result` | `success`, `denied`, `failure`, `unknown` |
| `reason_code` | Stable code for a failure or denial |
| `correlation_id` | Always present |
| `request_id`, `trace_id`, `execution_id`, `initiative_revision` | Lineage, when known |
| `details` | Redacted, at most 8 KiB |

Events of one execution save share its timestamp; they carry the committed
execution `revision` in `details` to order them against other saves. Order
between events with the same timestamp is otherwise undefined.

## What is recorded

Committed **in the same DynamoDB transaction** as the change (the change does
not happen without its event, and no event is written for a refused or
repeated call):

| Area | Actions | Actor |
| --- | --- | --- |
| Workspaces | `workspace.created`, `.updated`, `.archived` | the user |
| Tasks | `task.created`, `task.plan_accepted`, `task.approval_linked` | the user |
| Executions | `execution.admitted`, `.cancel_requested`, `execution.state.<state>` | the owner; `system:recovery` for state changes |
| Step attempts | `step.attempt.<outcome>`, `step.reconcile.<outcome>`, `step.decided.<state>` | the agent dispatched to; `system:recovery` when nothing was dispatched |
| Artifacts | `artifact.published`, `.approved`, `.abandoned` | the author, approver or reconciler |

Execution events are derived from the record before and after each committed
save, so resumes, status reads and other workers add nothing. If one save has
more step changes than fit in a DynamoDB transaction (100 items), the step
events are replaced by one `execution.steps.changed` summary rather than
dropped.

Through bridges from sinks earlier epics defined (same trail, same redaction):

| Bridge | Source | Recorded |
| --- | --- | --- |
| `AuthorizationAuditBridge` | `AuthorizationAuditSink` | every decision, allowed or denied. It raises on failure, so authorization fails closed without a durable record. |
| `BindingAuditBridge` | `BindingEventSink` | resource binding changes (logical identity only) |
| `RegistryAuditBridge` | `RegistryEventSink` | Initiative Profile changes |
| `GatewayAuditBridge` | Gateway telemetry sink | every governed tool invocation and its result |
| `AuditingApprovalRepository` | `ApprovalRepository` | approval requests and decisions |

The bridges are implemented and tested, but **`build_operational_state` does
not install them**: those services are constructed elsewhere, and their
composition must pass the bridge as the sink. Two limits apply to them:

- They write after (or, for authorization, as part of) the source's own
  commit, not in one transaction with it. The approval store remains the
  atomic source of truth for approvals; the trail holds a copy.
- Binding and registry events do not carry the acting principal, so the actor
  is the `system` name unless the composition supplies one. Authorization and
  registry events carry no request correlation ID; the decision ID or a
  derived value is used.

Not recorded: session start/end and session event text, reads (other than the
authorization decision for them), and raw tool or model payloads.

## Redaction

`AuditTrail.event` is the only constructor path and always applies
`RedactionPolicy`:

- keys naming credentials or content (`password`, `secret`, `token`,
  `authorization`, `api_key`, `prompt`, `payload`, `body`, `content`, `input`,
  `output`, `text`, `message`, `email`, ...) → `[REDACTED]`;
- values that look like credentials (bearer/basic tokens, JWTs, AWS access key
  IDs, private keys, GitHub tokens) → `[REDACTED]` under any key;
- objects of unknown type → `[REDACTED]`;
- depth, list length, key count and string length are capped; details over
  8 KiB are replaced by `{"redacted": "details_too_large"}`.

A deployment may pass a stricter policy (`build_operational_state(redaction=...)`)
with extra sensitive key fragments and lower limits. Limits cannot be raised.
The built-in call sites record identifiers, counts, kinds and changed field
names, never free text. Redaction is pattern based: it is a backstop, not a
guarantee that an arbitrary string contains no secret.

## Reading

`audit.list` (`AuditQueryService`): by day (default today, UTC) or by target,
newest first, paged. The caller must hold `initiative.policy.manage` in the
requested initiative; the decision goes to the authorization audit sink (and so
into this trail when `AuthorizationAuditBridge` is that sink). Partition keys carry the
initiative, so a query cannot return another initiative's events.

## Failure behaviour

- In-transaction events: if the event cannot be written the change fails with
  the service's storage error and nothing is committed.
- `AuditTrail.record` raises `audit_unavailable`; `try_record` is for events
  about something already refused or already committed elsewhere.
- `AuditTrail.failures` is published as `telemetry.dropped{source="audit"}`
  with an alarm definition.

## Storage controls (not provisioned here)

Required for the trail to be trustworthy in production; none exists yet:

- IAM: runtime roles get `PutItem`/`TransactWriteItems`/`Query` only on the
  table and no `UpdateItem`, `DeleteItem` or `BatchWriteItem` on audit items.
  Audit items share the operational table and are distinguished only by key
  shape; whether IAM conditions can isolate them or a dedicated audit table is
  needed is an open deployment decision.
- Point-in-time recovery and deletion protection (already in the table
  template), and CloudTrail data events for the table.
- An independent copy: DynamoDB Streams or export to S3 with Object Lock in a
  separate account, if tamper evidence is required.
- Retention: audit items never get a TTL. The retention period and archival
  are policy decisions that have not been made.
