# Console operations (Epic AIDLC-10)

Browser-facing operations on `POST /invocations` (`{"operation": "...", "request": {...}}`, bearer
credential authenticated by the existing receiving boundary). Code: `application/console/`,
wired by `composition/console.py`; each service answers `503 <name>_not_configured` when the
deployment did not compose it. Identity, permissions and initiative membership are always resolved
by the server **now**; nothing in a request grants authority and nothing is cached for the browser.

Errors are `{"error": "<code>"}`: `authorization_failed` 403, `*_not_found` 404, `invalid_*` 400,
`*_unavailable`/`*_not_configured` 503, anything else (conflicts such as `stale_*`) 409. Requests
reject unknown fields.

| Ticket | Operation | Request | Response | Who may call | Errors |
| --- | --- | --- | --- | --- | --- |
| 77/78 | `initiative.list` | `{}` | `{items: [{initiative_id, name, revision, roles}]}` | any authenticated caller; returns only initiatives they currently belong to (enabled membership, active initiative) | none |
| 77/78 | `access.get` | `initiative_id` | roles, capabilities, tool/admin permissions, `can_create_workspace`, `can_decide_approvals`, `can_manage_configuration`, `can_manage_memberships`, `initiative_revision` | enabled members | `authorization_failed` |
| 79 | `route.resolve` | `initiative_id`, `content`, `workflow_ids?`, `known_inputs?` | `outcome` (`routed`, `needs_input`, `unresolved`, `unavailable`, `denied`, `invalid`), `reason`, `rule`, `source` (`deterministic`/`classifier`), `capability`, `workflow_id`, `invocation_input`, `missing_inputs` | members with a capability grant | `authorization_failed` |
| 81 | `approval.list` | `initiative_id` | pending tool approvals with operation, risk, target, requester, policy reason, linked task state, evidence references, `can_decide` | `initiative.approval.manage` | `authorization_failed` |
| 81 | `approval.get` | `initiative_id`, `approval_id` | one approval (as above, any status) | approval managers; the requester for their own | `authorization_failed`, `approval_not_found` |
| 81 | `approval.approve` / `approval.reject` | `initiative_id`, `approval_id`, `expected_version` | the decided approval | `initiative.approval.manage`, human, not the requester | `authorization_failed`, `approval_not_found`, `stale_approval`, `approval_already_decided`, `approval_unavailable` |
| 82 | `initiative.options` | `initiative_id` | logical repositories, Jira projects, artifact stores, workflows and the caller's capabilities | enabled members | `authorization_failed` |
| 82 | `initiative.get` | `initiative_id` | `{status, revision, profile}` (logical settings only) | `initiative.policy.manage` | `authorization_failed` |
| 82 | `initiative.validate` | `initiative_id`, `profile` | `{valid, findings[{severity, code, path, message, validator}], current_revision}`; changes nothing | `initiative.policy.manage` | `authorization_failed` |
| 82 | `initiative.activate` | `initiative_id`, `profile`, `expected_revision` | `{status, revision, profile}` | `initiative.policy.manage` | `authorization_failed`, `validation_failed`, `stale_revision`, `audit_unavailable` |
| 82 | `initiative.revisions` | `initiative_id` | `{current_revision, items[{revision, reason, created_at, source_revision}]}` newest first | `initiative.policy.manage` | `authorization_failed` |
| 82 | `membership.list` | `initiative_id` | `{items[{principal_id, roles, enabled, etag}]}` | `initiative.membership.manage` | `authorization_failed` |
| 82 | `membership.set` | `initiative_id`, `principal_id`, `roles`, `enabled`, `expected_etag?` | the member | `initiative.membership.manage` | `authorization_failed`, `invalid_role`, `cannot_modify_self`, `stale_membership`, `audit_unavailable` |

## Behaviour that matters

* **Directory and access.** `initiative.list` never reveals an initiative the caller is not an
  enabled member of. `access.get` replaces the UI's old audit-list probe. The flags are for what to
  *show*; every operation still authorizes itself.
* **Auto routing** reuses `DeterministicRouter` and, only when the router leaves a request
  unresolved and the initiative enabled it, `ClassifierFallback`. It returns which capability or
  workflow was selected and the inputs to submit; it creates and runs nothing. The caller then uses
  the existing `task.create` -> `task.submit_plan` -> `task.start` path, so acceptance and execution
  are unchanged. `needs_input` names required fields the request did not supply. A capability with
  no healthy, permitted agent is `unavailable`. Explicit actions skip this operation. The planner
  accepts caller-built graphs only: there is no automatic multi-step plan generation, so Auto always
  proposes one step.
* **Tool approvals are not artifact sign-off.** They are the human gate the tool policy puts in
  front of a high-risk action. A decision records the decision (audited through the approval
  repository) and never runs the action. The "reason" is the policy reason, since the record stores
  the policy decision rather than free text; the *target* is the logical target. The linked task is
  found through an approval reference written when the approval is linked to a task
  (`task.link_approval`); the response shows that task's persisted state and what the decision
  means for it. Evidence is references to the task's artifacts the reviewer can read. There is no
  diff attachment on an approval record. Jira AIDLC-81 asks to approve/reject high-risk actions, not
  artifacts, so artifact rejection was not added.
* **Concurrency.** `approval.approve/reject` need the version the reviewer saw; a changed approval
  is `stale_approval`, a decided one `approval_already_decided` (repeating your own decision is
  idempotent). `initiative.activate` needs `expected_revision`; `membership.set` needs the member's
  `etag`.
* **Configuration.** Activation validates again on the server, so skipping `initiative.validate`
  cannot activate an invalid profile; warnings do not block. The audit event is recorded before the
  change, so an unavailable audit trail stops it. Profiles hold logical settings only; provider
  credentials and physical resources are in Resource Bindings and secrets, which no operation reads
  or writes. Rollback and disabling an initiative are not exposed.
* **Memberships.** Administrators cannot change their own membership, cannot grant
  `platform_admin`, and every change is audited. Memberships are keyed by subject only (not
  provider), as in the existing authorization model. Removal is `enabled: false`.

## What a deployment must supply

`MembershipAdminRepository` (a durable one; only in-memory exists), an approval repository
(`ApprovalRepository`, with the human-identity verifier), the same `contexts`, `authorization`,
`InitiativeRegistry` and `AuditTrail` as the host, and, for Auto routing, a `DeterministicRouter`,
the `AgentRegistry`, and optionally a `ClassifierFallback` over a governed model provider.

## Full-stack composition and browser suite

`tests/support/fullstack.py` composes the host, these console services, the orchestrator with the
persisted task flow and two real hosted capability agents (Investigation, Change Impact) reached
over the official A2A client. Doubles exist only for identity (a token table), DynamoDB/S3
(in-process), the model provider, the routing classifier's model call and the connector data.
`scripts/fullstack_server.py` serves it on loopback for the UI's Playwright suite
(`npm run test:fullstack` in `ai-dlc-ui`, documented in that repository's
`docs/full-stack-e2e.md`); `tests/test_fullstack_world.py` drives the same composition over HTTP
without a browser.

Building it found one platform defect, fixed here: the capability host answered `SendMessage` with
a bare `Task`, which the official SDK client (the orchestrator's) cannot parse. It now answers the
protocol's `SendMessageResponse` envelope; `CancelTask` still answers a bare `Task`.

Remaining dependencies for a deployment: a durable `MembershipAdminRepository` (only the in-memory
one exists), a rollback operation if the UI should offer one, per-revision profile content in
`initiative.revisions`, a planner that produces multi-step plans from free text, and a diff
artifact on approvals.
