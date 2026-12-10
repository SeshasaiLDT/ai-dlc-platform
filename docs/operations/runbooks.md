# Operational Runbooks and Incident Response

Status: First edition (AIDLC-91), written from the code and infrastructure definitions. **No procedure here has been exercised in a deployed environment.** Treat the first use of each as a rehearsal and correct this document afterwards.

Environment names below use `staging`; resource names follow `aidlc-<environment>-...`. Commands assume the environment variables from the [deployment guide](staging-deployment.md).

## Ownership and escalation

Roles, not people. The platform owner assigns names and contact routes before staging is used by anyone other than the team that built it (open item O-1 in [acceptance tracking](acceptance-tracking.md)).

| Role | Owns | Escalate to it when |
| --- | --- | --- |
| On-call operator | First response to every alarm; the procedures below | An alarm fires or a user reports a failure |
| Platform engineer | Platform code, infrastructure definitions, deployments | The operator cannot restore service with a runbook, or a code or infrastructure change is needed |
| Platform owner | Risk decisions, access to the environment, communication to users | Any data-access incident; any decision to roll back, disable a capability or take the environment down |
| Security contact | Incident handling, evidence, credential revocation | Suspected unauthorized access, credential exposure, or cross-initiative disclosure |
| Identity provider owner | Sign-in, users, token configuration | Sign-in fails for everyone, or a user must be disabled |
| External system owners (Git, Jira, ServiceNow) | Their systems and the credentials issued to the platform | Once connectors exist: outages or suspected misuse of those credentials |
| AWS account owner | Quotas, service limits, account-level controls | A quota blocks recovery; an AWS service event |

Severity guide:

| Severity | Meaning | Response |
| --- | --- | --- |
| 1 | Suspected unauthorized data access or credential exposure | Immediately: security contact and platform owner. Contain first. |
| 2 | No user can sign in or run tasks | Operator now; platform engineer within the hour |
| 3 | One capability or dependency is failing; other work continues | Operator in working hours |
| 4 | Degraded, with a workaround | Next working day |

## Where to look first

| Source | What it tells you |
| --- | --- |
| CloudWatch dashboard `aidlc-staging-platform` | Failures by source and domain, ready agents per capability, uncertain executions, model budget |
| Alarm topic `aidlc-staging-alarms` | Every alarm below notifies here |
| Log group `/aws/lambda/aidlc-staging-control-plane` | Control plane: one JSON line per span, with `trace_id`, `request_id`, `initiative_id`, `execution_id`, `error_code` |
| Log groups `/aws/bedrock-agentcore/runtimes/<runtime-id>-DEFAULT` | One per agent: the same structured lines from the agent side |
| Log group `/aidlc/staging/api-access` | Route, status and latency of each API request. No bodies, no tokens |
| Log group `/aidlc/staging/vpc-rejects` | Network connections the agents' security groups refused |
| Console: a task's page, and `task.trace` / `audit.list` operations | What happened to one task, and who did what |
| CloudTrail trail `aidlc-staging-audit` | Changes to infrastructure, and every read of a connection secret |

Start from a task: its `trace_id` appears in every log line of every component it touched.

```sh
aws logs filter-log-events --log-group-name /aws/lambda/aidlc-staging-control-plane \
  --filter-pattern '{ $.trace_id = "<trace id>" }' --query 'events[].message' --output text
```

The platform never logs prompts, model output, document content, tokens or credentials. If you need content, read the task's result and artifacts through the console as an authorized member.

Error codes are stable and safe to quote in tickets. Failure domains: `platform` is ours to fix; `dependency` is a remote agent, tool, model or store; `caller` is a bad request or missing permission.

---

## Agent failure

**Signals.** Alarm `NoReadyAgent<Capability>`; alarm `DependencyFailuresA2A` or `PlatformFailuresA2A`; tasks for one capability end `failed` with `remote_execution_failed` or `agent_not_found`; planning refuses with `agent_not_found`.

**Blast radius.** One capability. Each agent is its own runtime with its own role; the others keep working. Steps already completed are kept.

**Diagnose.**

1. Which runtime, and what state is it in?
   ```sh
   terraform -chdir=infrastructure/terraform/platform output agent_runtimes
   aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id <id> --query '{status:status,version:agentRuntimeVersion}'
   ```
   The control plane dispatches only to runtimes reporting `READY`, and re-checks at most once a minute per execution environment.
2. Read that runtime's log group for start-up errors. `configuration_invalid` means an environment variable is wrong or the seed failed to load; the message names variables, never values.
3. If the runtime is `READY` but calls fail, look for `authentication_failed` (see Auth failure) or errors reaching the database, Secrets Manager or Bedrock (see Model or tool outage).
4. Check `/aidlc/staging/vpc-rejects` for refused connections from the agent subnets.

**Recover.**

| Cause | Action |
| --- | --- |
| Bad build | Roll back to the previous build ([rollback](staging-deployment.md#rollback)). |
| Bad configuration or seed | Correct it, `plan <deployed SHA>`, `apply`. A runtime update starts fresh containers. |
| Runtime stuck in a failed state | Re-apply the deployed build; Terraform replaces a runtime only if the plan says so. Read the plan first. |
| AgentCore service event | Nothing to fix. Tasks for that capability fail plainly; users can resume later. Tell users. |

**Escalate** to the platform engineer if the runtime is `READY`, the logs show no error, and calls still fail.

**Afterwards.** Tasks that failed are not retried automatically. Their owners can resume them from the task page; completed steps are not repeated.

## Model or tool outage

Covers the model provider, retrieval (the knowledge database), and, once they exist, MCP tools behind the gateway.

**Signals.** Alarms `DependencyFailuresModel`, `DependencyFailuresTool`, `DependencyFailuresGateway`, `ModelBudgetExhausted`, `aidlc-staging-knowledge-db-capacity`; tasks fail with `model_overloaded`, `rate_limited`, `provider_unavailable`, `budget_exhausted`, or report a source as unavailable with no evidence.

**What the platform does on its own.** Classifies the failure; retries only what is safe to retry; falls back to another registered model deployment when the task's policy allows; never reports a task as successful when its model or evidence source failed. A slow model slows agent work only: reads and task status stay fast.

**Diagnose.**

1. Model: is it throttling, an outage or a budget?
   ```sh
   aws logs filter-log-events --log-group-name /aws/bedrock-agentcore/runtimes/<runtime-id>-DEFAULT \
     --filter-pattern '{ $.status = "error" }' --query 'events[].message' --output text | tail
   ```
   `rate_limited`: Bedrock quota. `model_not_found` or `authorization_failed`: model access was not enabled, or the model ARN is missing from `model_resource_arns`. `budget_exhausted`: the task or initiative budget in the seed.
2. Knowledge database: is the cluster available, and are credentials valid?
   ```sh
   aws rds describe-db-clusters --db-cluster-identifier aidlc-staging-knowledge --query 'DBClusters[0].{status:Status,capacity:ServerlessV2ScalingConfiguration}'
   ```
   `knowledge_unavailable` with no database error usually means the reader secret is missing, denied or malformed.
3. Gateway tools (when deployed): the gateway's own logs, then the target function's.

**Recover.**

| Cause | Action |
| --- | --- |
| Bedrock throttling | Wait; request a quota increase through the account owner if it recurs. |
| Bedrock outage in the region | Nothing to fix. Consider adding a fallback deployment in another model family to the seed. |
| Model access not enabled | Enable it in the Bedrock console; no deployment needed. |
| Budget exhausted | A platform-owner decision to raise it in the seed. |
| Database at capacity | Raise `db_max_capacity`, `plan`, `apply`. |
| Reader credential rejected | `scripts/deploy/platform.sh database` (rotates it). |
| External system down (future) | Nothing to fix here; contact that system's owner. |

**Escalate** to the platform engineer if failures are classified `unclassified` (alarm `UnclassifiedFailures`): the platform met an error it has no mapping for.

## Auth failure

**Signals.** Users cannot sign in; every API call answers 401 `authentication_failed`; a user who could work yesterday gets 403 `authorization_failed`; agents answer 401 while the control plane accepts the same user.

**Diagnose.** Separate the three layers.

| Symptom | Layer | Check |
| --- | --- | --- |
| The sign-in page fails or loops | Identity provider or console configuration | The console's `VITE_OIDC_AUTHORITY` and client ID match the pool; the callback URL `https://<console>/signin/callback` is registered on the client |
| Sign-in works, every call is 401 | Token validation | `AIDLC_DEPLOY_OIDC_ISSUER`, `_JWKS_URI` and `_AUDIENCES` on the function match the provider; the function can reach the JWKS URL |
| Control plane accepts, agents refuse | Agent-side validation | Agents reach the JWKS URL only through the NAT gateway: check `enable_nat_egress` and `/aidlc/staging/vpc-rejects`. Check the runtime's JWT authorizer matches the same issuer and client |
| Every call fails for every user at once, on one or both sides | The provider's signing keys could not be read | Provider outage or blocked egress. Nobody is accepted without a verified signature: this fails closed |
| One user gets 403 or sees no initiatives | Authorization, not authentication | Their `sub` is in the seed's memberships for that initiative with the right role |
| Everyone was signed out at once | The provider rotated signing keys | Expected: new keys are picked up within about ten seconds |

**Recover.** Fix the configuration and re-apply, or correct the seed. To remove a user's access immediately, disable the user at the identity provider **and** remove them from the seed: a token already issued stays valid until it expires (up to 60 minutes).

**Escalate** to the identity provider owner for provider-side failures; to the security contact if a token is believed stolen (then follow Data-access incidents).

## Stuck tasks

**Signals.** A task stays `waiting` or `active`; alarm `UncertainExecutions`; alarm `aidlc-staging-control-plane-near-timeout`; alarm `aidlc-staging-control-plane-errors`.

**How work proceeds.** `task.resume` answers at once and hands the drive to an asynchronous invocation of the control-plane function. That invocation is never retried by Lambda. State is saved after every step, so a lost invocation loses no completed work.

**Diagnose** from the task's status:

| State | Meaning | Action |
| --- | --- | --- |
| `waiting`, no step active, no recent log lines for its `execution_id` | The hand-off was lost, or the drive ended early | The task's owner resumes it from the task page. Safe: completed steps are not repeated |
| `waiting` with a step `uncertain` | The platform sent work to an agent and never learned the outcome (timeout, lost environment) | **Do not** look for a way to force it. The step is not sent again automatically because it may have had effects. Check the agent's logs for that `execution_id` to learn what happened, then the owner starts a new task for the remaining work |
| `waiting` with reason approval | A person has to decide | Remind the reviewer; alarm `SlowApprovals` covers this |
| `active` for longer than 15 minutes | The driving invocation was cut off before it could record anything | It becomes `uncertain` when its claim expires; then as above |
| Resume answers 503 `execution_dispatch_unavailable` | The function could not invoke itself | Check the function's role still allows `lambda:InvokeFunction` on itself, and the account's concurrency limit |

```sh
aws logs filter-log-events --log-group-name /aws/lambda/aidlc-staging-control-plane \
  --filter-pattern '{ $.execution_id = "<execution id>" }' --query 'events[].message' --output text
```

**Cancel.** The task's owner cancels from the task page. A cancelled task does no further agent work, even if a drive was already queued.

**Escalate** to the platform engineer if many tasks become uncertain together (a plan needs more than the 15-minute function limit: see the Lambda or ECS criteria in the [topology](../architecture/aws-deployment-topology.md#lambda-or-ecsfargate)), or if resumes are lost repeatedly.

There is no operator command to edit task state, and none should be added under incident pressure.

## Failed deployment

**Signals.** `apply` ends with an error; the smoke test fails; alarms `aidlc-staging-control-plane-errors` or `aidlc-staging-api-5xx` shortly after a deployment; every request answers 500 or 503.

**Diagnose.**

1. `scripts/deploy/platform.sh smoke`: which check fails?
2. Function start-up: a `DeploymentConfigError` in the function's log names the invalid variables. A seed that does not validate stops the function from starting, by design.
3. Agents: see Agent failure.
4. Console only: the bucket's contents and the CloudFront invalidation.
5. What changed: `scripts/deploy/platform.sh builds` shows the deployed build; `git log <previous>..<deployed>` shows what is in it.

**Recover.** If the cause is not obvious within fifteen minutes, roll back first and diagnose afterwards ([rollback](staging-deployment.md#rollback)). A failed `apply` is recovered by fixing the cause and running `plan` and `apply` again; never by deleting resources by hand.

**Escalate** to the platform engineer for any rollback that does not restore the smoke test; to the platform owner before restoring data from backup.

## Data-access incidents

Any suspicion that someone saw, changed or exported data they should not have, or that a credential or token was exposed. Severity 1 until shown otherwise.

**First fifteen minutes: contain, preserve, notify.**

1. Notify the security contact and the platform owner. Do not investigate alone.
2. Contain the specific path, narrowest first:

   | Suspected path | Containment |
   | --- | --- |
   | A user account | Disable the user at the identity provider; remove them from the seed and re-apply |
   | A stolen user token | As above. It expires within 60 minutes; if that is too long, take the API offline (below) |
   | The knowledge database credential | `scripts/deploy/platform.sh database` rotates it at once |
   | A future Git, Jira or ServiceNow credential | Revoke it at that system; its owner issues a new one |
   | An agent behaving unexpectedly | Set `agent_secret_types` for that capability to an empty list and re-apply: it can no longer read any connection secret |
   | Unknown or broad | Take the API offline: detach the `POST /invocations` route or set the function's reserved concurrency to zero. The console stays up and shows errors |

3. Preserve evidence before changing anything else. Do not delete logs, items, objects or secret versions.

**Establish what happened.**

| Question | Source |
| --- | --- |
| Which user did what, in which initiative | The platform audit trail (`audit.list`), keyed by principal, initiative and time |
| What a task read and produced | `task.trace` for that task; its artifacts |
| Was another initiative's knowledge returned | Search agent logs for `knowledge_isolation_violation`: the platform voids such a result and records it. Its absence does not prove absence of leakage through another path |
| Who read a connection secret | CloudTrail: `GetSecretValue` events for `aidlc/staging/connections/*`, by role and time. Only agent roles should appear |
| Who used the Data API against the knowledge database | CloudTrail: `rds-data` `ExecuteStatement` events. Only the deployment role, only during `database` runs |
| Who changed the seed or infrastructure | CloudTrail; S3 object versions of the seed |
| Network exfiltration | NAT gateway flow logs are not enabled by this stack; `/aidlc/staging/vpc-rejects` shows only refused connections. This is a known gap (decision D-2) |

**Cross-initiative disclosure specifically.** If a member of one initiative may have seen another's content: record the task, user and time; export that task's trace; stop using the shared knowledge location for the affected initiatives until the cause is known; and treat the retrieval filters as suspect, not the user.

**Recover.** Rotate every credential that could have been exposed, not only the one confirmed. Restore service only when the security contact agrees. A point-in-time restore of the table or the database is a platform-owner decision.

**Afterwards.** Write up the timeline, cause, what data was involved, and what changes. Update the [threat model](../security/threat-model.md) with the path that was used.

---

## Resilience exercises for staging

The local workloads in `tests/performance` inject failures in process. The staging equivalents need an operator and authorization, and are how AIDLC-89 and AIDLC-90 are closed. Record each result in `docs/testing/performance-and-resilience.md`.

| Exercise | How | Expect |
| --- | --- | --- |
| Load at expected concurrency | `python -m performance --target staging ...` | Objectives in `configs/slo/platform-slo.yaml` |
| One agent unavailable | Deploy that capability with an image digest that does not exist, or remove its role's ECR permission | Other capabilities unaffected; `NoReadyAgent*` alarm; planning refuses that capability |
| Model throttled | Use a model deployment with a very low quota in the seed | Tasks fail `rate_limited` or fall back; no false success |
| Database unavailable | Stop the cluster's writer or revoke the agents' security-group rule | Retrieval reported unavailable; tasks do not hang; recovery without redeploying |
| Credential rotated mid-run | Run `database` while tasks are in flight | At most one failed connection per agent process, then recovery |
| Long task | A plan with several steps approaching 15 minutes | Steps persist; a cut-off step is `uncertain`, never repeated |
| Lost environment | Update the function's configuration during a drive | Task resumable; no completed step repeated |
| Session isolation | Two users in different initiatives run tasks concurrently | No shared state in results, traces or logs |

## Routine checks

| When | Check |
| --- | --- |
| After every deployment | Smoke test; dashboard for ten minutes |
| Weekly | Alarm topic has a confirmed subscriber; no alarm in `INSUFFICIENT_DATA` that should have data |
| Monthly | CloudTrail: only agent roles read connection secrets; ECR scan findings for the deployed digests |
| On any personnel change | Deploy-role access; seed memberships; identity provider users |
