# Connections and Configuration

How administrators connect an initiative's systems (GitHub, GitLab, Bitbucket, Jira, ServiceNow,
PostgreSQL/pgvector knowledge stores) and configure model deployments through the Admin portal.
Setup steps, AWS resources and provider permissions are in
[`docs/operations/connections-setup.md`](../operations/connections-setup.md).

Nothing here replaces an existing contract. A connection is new; everything it plugs into
already existed.

| Concern | Existing contract reused | What this adds |
| --- | --- | --- |
| Which physical system a logical resource is | `ResourceBindingRegistry` ([resource-resolution](resource-resolution.md)) | a durable repository, and an access ceiling (`read`/`write`) on each binding |
| Credentials | `ConnectionSecrets` / `SecretRef` ([secrets](../security/secrets-and-credentials.md)) | `resolve_for` (administrative validation) and `reference` (the one valid name) |
| Who may administer | `AuthorizationService`: `platform.manage`, `initiative.policy.manage` | a durable platform-administrator repository with a deployment bootstrap |
| Initiative configuration, budgets, escalation, review policy | Initiative Profile via `initiative.validate` / `initiative.activate` | `initiative.onboard`; durable initiative and membership repositories |
| Model deployments | `ModelRegistryAdmin` / `ModelRegistryReader` ([model-registry](model-registry.md)) | console operations, a durable repository, a Bedrock inventory |
| Enterprise tool calls | AgentCore Gateway, `GatewayRouter`, `GatewayLambdaTarget`, `Governed*Service` ([agentcore-gateway](agentcore-gateway.md)) | live provider adapters, the target function entry point, the runtime's MCP transport |
| Audit | `AuditTrail` (intent before the write, outcome after) | platform-scoped events and `audit.platform` |

## Model

```
Connection (platform configuration)                 Resource Binding (per initiative)
  connection_id   "acme-github"       <---alias---    environment / initiative / type / logical id
  provider_id     github                               details  (owner + repository, table, ...)
  settings        base_url, owner                      access   read | write   (ceiling)
  secret_ref      <prefix>/<env>/connections/git-repository/acme-github
  access          read_only | read_write
  initiatives     {travel-platform, ...}   <- which initiatives may be assigned it
  status          enabled | disabled
  health, last_validated_at, last_error (a code), secret_version, revision
```

* A **connection** says how to reach one external system. It holds no credential: `secret_ref`
  must equal the name the platform derives from the environment, the provider's type and the
  connection's ID. An ARN, another environment's name or another type's name is refused
  (`invalid_secret_ref`), so a stored connection can never be pointed at a secret it was not
  made for.
* An **assignment** is a Resource Binding whose `connection_alias` is the connection's ID. It
  can only be written for a slot the initiative's active profile declares (a repository, the
  Jira integration, a knowledge source), for a connection offered to that initiative, with a
  provider that matches the profile's, and with read/write only when the connection is
  read/write **and** the profile's write policy allows it.
* An initiative may bind **any number of knowledge sources**, to the same or different pgvector
  connections. `connection.assignments` also returns the deployment's retrieval options (mode,
  reranking, embedding profile and dimensions, candidate limits) read-only: they are deployment
  configuration, not per-initiative settings.

### Provider catalog

`application/connections/catalog.py` describes each provider once: its settings fields (the
Admin portal renders the form from them), the secret fields it needs, its Resource Binding type
and whether it can write. A provider is added by registering a `ProviderDescriptor` and
attaching a `ConnectionProbe` (`validate`, `discover`), and, if agents should use it, a provider
adapter behind an existing or new governed service and Gateway target. qTest
(`ConnectionKind.TEST_MANAGEMENT`) and further database MCP servers fit this shape; neither is
implemented.

Connection URLs must be `https`, a DNS name (no IP literal, no credentials, query or fragment,
port 443 only, no `.local`/`.internal`), and inside `AIDLC_DEPLOY_CONNECTION_HOSTS` when that
is set.

## Operations

All on `POST /invocations`, like every console operation. "Platform admin" is a principal with
`platform.manage`; "initiative admin" has `initiative.policy.manage` on the named initiative.

| Operation | Who | Notes |
| --- | --- | --- |
| `platform.access` | anyone authenticated | `{platform_admin}` |
| `connection.catalog` | either admin | providers, fields, `secret_ref_template`, credential help |
| `connection.list` / `connection.get` | platform admin: all. Initiative admin (`initiative_id` required): only connections offered to that initiative, and only that initiative in `initiatives` | never a secret value |
| `connection.create` / `connection.update` / `connection.set_status` | platform admin | `expected_revision`; `stale_connection` on conflict. Removing an initiative that still has assignments, or lowering access below an existing read/write assignment, is refused (`connection_in_use`). Disabling is always allowed and takes effect at once |
| `connection.test` | either admin | reads the secret, calls the provider, records `health`, `last_validated_at`, `last_error` |
| `connection.rotate` | platform admin | re-reads the secret past the cache, validates, records the new `secret_version` |
| `connection.targets` | either admin | repositories, projects or tables the credential can see, for selection |
| `connection.assignments` / `connection.assign` / `connection.unassign` | either admin, for their initiative | `expected_revision` on change; `stale_assignment` on conflict |
| `model.list` | either admin | registered deployments, eligible roles, options |
| `model.available` | platform admin | what Bedrock offers in the deployment's region |
| `model.register` / `model.update` / `model.set_enabled` | platform admin | a new deployment is registered disabled; `stale_model` on conflict |
| `initiative.onboard` | platform admin | creates an initiative from a validated profile and names its first administrator; `dry_run` returns findings only |
| `audit.platform` | platform admin | the platform's trail: connections, model deployments, onboarding |

Budgets, quotas, escalation and independent-review policy are the Initiative Profile's
`reasoning`, `review` and `inference_controls` sections. The Model Configuration screen edits
them through `initiative.validate` and `initiative.activate`; there is no second policy store.

Every mutation records `..._requested` before the write (if that fails, nothing changes:
`audit_unavailable`) and an outcome after it; `audit_recorded: false` in a response means the
change committed but its outcome event did not. Events carry identifiers, revisions and error
codes, never settings values, secret names or provider messages.

### What a validation failure says

`last_error` is one of a fixed set of codes: `secret_not_found`, `secret_access_denied`,
`secret_malformed`, `secret_missing_fields`, `secret_unavailable`, `credential_rejected`,
`permission_denied`, `endpoint_not_found`, `endpoint_unreachable`, `endpoint_timeout`,
`unexpected_response`, `rate_limited`, `probe_not_available`. A provider's response body, an
SDK message, a host name or a secret name never reaches the browser, the audit trail or a log.

## Isolation

* A connection's secret document lists `allowed_initiatives`. Creating or widening a connection
  requires the secret to allow **every** initiative the connection is offered to; a tool call
  resolves the secret for exactly the calling initiative.
* At use (`ConnectionRuntime`), independently of the binding: the connection must exist, be the
  binding's type, be enabled, be offered to the calling initiative, and be read/write for a
  write. A binding left behind by an administrative mistake therefore cannot reach a connection
  its initiative was never offered.
* A read binding refuses write resolution (`resource binding is read-only`) before any provider
  is called.
* The DynamoDB binding repository keeps the registry's cross-initiative rules (no two
  initiatives on one dedicated location, mandatory filters on shared locations) under
  concurrency: every write is a transaction that also advances a guard item's version, so two
  conflicting assignments cannot both commit.
* An initiative administrator sees and assigns only connections offered to their initiative,
  and is told `connection_not_found` for any other.

## Persistence

`AIDLC_DEPLOY_CONFIGURATION_STORE=dynamodb` stores configuration in the operational table (see
[operational-state-model](operational-state-model.md#configuration)). Every write is conditional
on the revision the administrator saw. The seed file then only creates records that do not
exist: what an administrator changed survives a restart and a redeployment. Only the control
plane bootstraps; agent runtimes and Gateway targets read.

With the default `seed`, configuration is read-only from the seed and these operations answer
`503 <service>_not_configured`, as before.

### Administrator bootstrap

`AIDLC_DEPLOY_PLATFORM_ADMINS` (Terraform `platform_admins`) lists identity-provider subject
IDs. They are platform administrators from the first request, by configuration reviewed like
code, and cannot be removed through the API. The `platform_admin` role's meaning
(`platform.manage`) is fixed by the composition; a seed's role grants cannot widen it.

A platform administrator is deliberately not an initiative administrator: they onboard an
initiative and name its administrator, and from then on that person manages its configuration
and members.

## Tool calls at run time

```
agent runtime --MCP tools/call (SigV4)--> AgentCore Gateway --Lambda--> gateway_target.handler
   GatewayRuntimeAccess                                                  GatewayLambdaTarget
   one-use invocation reference                                          GatewayRouter
   (DynamoDB, shared)                                                    Governed{Jira,ServiceNow,RemoteGit}Service
                                                                         ConnectionRuntime -> secret -> provider HTTPS API
```

`deployment/gateway_target.py` is the Lambda entry point of each of the three targets
(`AIDLC_DEPLOY_GATEWAY_TARGET` = `Jira`, `ServiceNow`, `RemoteGit`); each reads only its own
connection type's secrets. `adapters/gateway/transport.py` is the runtime's side. With no
Gateway configured the runtime keeps the fail-closed transport.

Live adapters: `adapters/git_remote/{github,gitlab,bitbucket}.py`, `adapters/jira/cloud.py`,
`adapters/servicenow/table_api.py`, over one HTTP boundary (`adapters/connections/http.py`: no
redirects, bounded time and response size, content-free failures, one retry of a refused
credential after re-reading the secret).

Known adapter limits, chosen over guessing:

* GitLab and Bitbucket `update_branch` never move a branch (their REST APIs cannot do it
  fast-forward-only); it succeeds only if the branch is already at the commit. Commits reach
  the remote over the Git protocol, which is the workspace hand-off's job.
* Bitbucket diffs carry counts, not patch text. GitHub compares see at most 300 files.
* Jira and ServiceNow answer a provider's 400/409/422 as `MALFORMED_UPSTREAM_RESPONSE`, because
  their failure contracts have no invalid-argument code.
* Jira supports email + API token (basic) only; OAuth and scoped tokens are not implemented.
* ServiceNow `add_comment` returns a synthetic entry ID (the Table API returns no journal row).

## Not wired yet

* **Gateway infrastructure.** The target entry point, transport and configuration exist and are
  tested offline; Terraform does not yet create the three target functions or pass the Gateway's
  URL and IDs to the agent runtimes. See the setup guide for the exact resources.
* **Approvals at the Gateway targets.** The approval store is process-local, so an operation
  whose tool policy requires approval is denied at the target rather than run.
* **Tool policy administration.** Tool policies come from the seed (`tool_policies`); with none,
  every enterprise tool is unavailable regardless of what is connected.
* **Workspace clone.** `GitSourceNotConnected` still stands in for the workspace Git source.
* **pgvector validation from the control plane** needs a network path to the database, which
  the control-plane function does not have; it reports `endpoint_unreachable` there.
* **Live validation** of every adapter against a real tenant: see the setup guide.

Model escalation and conversational orchestration gaps are analysed separately in
[model-escalation-gaps](model-escalation-gaps.md).

## Tests

| Suite | Covers |
| --- | --- |
| `tests/test_console_connections.py` | administration over in-memory and DynamoDB stores: authorization, secret references, validation outcomes, rotation, assignments, concurrency, audit, cross-runtime visibility |
| `tests/test_console_models.py` | model configuration and the Bedrock inventory |
| `tests/test_configuration_dynamodb.py` | durable initiative, membership, platform-admin and model repositories |
| `tests/contracts/test_live_provider_contracts.py` | the five adapters and probes against recorded-shape fixtures; no socket is opened |
| `tests/test_deployment_connections.py` | the deployed composition: bootstrap, durable configuration across cold starts, a tool call through the Gateway target, the MCP transport |
| `tests/test_fullstack_world.py` | the composed stack the UI's browser suite runs against |
