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
| Credentials | `ConnectionSecrets` / `SecretRef` ([secrets](../security/secrets-and-credentials.md)) | `reference` (the one valid name), `allowed_hosts` in the secret, and a validation function that is the only administrative reader |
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
  validated_endpoint   fingerprint of the provider + settings last tested successfully
```

* A **connection** says how to reach one external system. It holds no credential: `secret_ref`
  must equal the name the platform derives from the environment, the provider's type and the
  connection's ID. An ARN, another environment's name or another type's name is refused
  (`invalid_secret_ref`), so a stored connection can never be pointed at a secret it was not
  made for.
* A connection is **used only at the endpoint that was tested**. `validated_endpoint` is set by
  a successful `connection.test` (or `connection.rotate`). A new connection, and one whose
  settings changed, reports `validation_required: true` and every use of it is refused
  (`connection_unvalidated`) until it is tested again.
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

### Where a credential may be sent

Four things must agree before a credential leaves the platform, and an administrator who can
edit a connection controls only the first:

1. **The connection's URL**: `https`, a DNS name (no IP literal, credentials, query, fragment
   or `.`/`..` path segment), port 443, no `.local`/`.internal`.
2. **The provider's hosts**: GitHub `api.github.com`, GitLab `gitlab.com`, Bitbucket
   `api.bitbucket.org`, Jira `<tenant>.atlassian.net`, ServiceNow `<tenant>.service-now.com`.
   Any other host (a self-hosted instance) must be listed in `AIDLC_DEPLOY_CONNECTION_HOSTS`.
   Nothing is allowed by default, and the stored URL is checked again on every use, so
   withdrawing an approval takes effect without editing connections.
3. **The secret's own `allowed_hosts`**: whoever writes the secret lists the exact hosts it may
   be sent to. A secret without the list is never sent (`secret_endpoint_unbound`); a
   connection pointing anywhere else is refused (`endpoint_not_approved`). Re-pointing a
   connection therefore cannot forward its existing credential: the secret must be rewritten
   to name the new host, by someone with access to the secret store.
4. **A successful test of exactly that endpoint** (`validated_endpoint`, above).

At the socket (`adapters/connections/client.py`): the host is resolved once, every address in
the answer must be public (no private, loopback, link-local, carrier-NAT or metadata address),
and the connection is made to that checked address, so a second DNS answer cannot redirect it.
TLS is verified against the host name. Redirects are never followed, no proxy or environment
setting is honoured, and request paths are built from the base URL plus encoded segments.
`tests/security/test_connection_egress.py` holds the regression tests.

A knowledge (pgvector) connection has no URL: its host is part of the secret and it is reached
only from inside the VPC.

## Operations

All on `POST /invocations`, like every console operation. "Platform admin" is a principal with
`platform.manage`; "initiative admin" has `initiative.policy.manage` on the named initiative.

| Operation | Who | Notes |
| --- | --- | --- |
| `platform.access` | anyone authenticated | `{platform_admin}` |
| `connection.catalog` | either admin | providers, fields, `secret_ref_template`, credential help |
| `connection.list` / `connection.get` | platform admin: all. Initiative admin (`initiative_id` required): only connections offered to that initiative, and only that initiative in `initiatives` | never a secret value |
| `platform.status` | either admin | what this deployment has wired (validation, Gateway and its targets, workspace Git, durable approvals, model inventory) and connection counts by status and health |
| `connection.create` / `connection.update` / `connection.set_status` | platform admin | `expected_revision`; `stale_connection` on conflict. Creating reads no secret. Changing settings sets `validation_required`. Removing an initiative that still has assignments, or lowering access below an existing read/write assignment, is refused (`connection_in_use`). Disabling is always allowed and takes effect at once |
| `connection.test` | either admin | asks the validation function to test the stored revision; records `health`, `last_validated_at`, `last_error`, `validated_endpoint`. `stale_connection` if the connection changed meanwhile; `503 validation_unavailable` if the function is not deployed or did not answer |
| `connection.rotate` | platform admin | the same, re-reading the secret past the cache; records the new `secret_version` |
| `connection.targets` | either admin | repositories, projects or tables the credential can see, with the `connection_id` and `connection_revision` they were read from |
| `connection.assignments` / `connection.assign` / `connection.unassign` | either admin, for their initiative | `expected_revision` on change; `stale_assignment` on conflict. `connection_revision` (from `connection.targets`) refuses a target chosen from an earlier revision of the connection (`stale_connection`) |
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
`unexpected_response`, `rate_limited`, `probe_not_available`, `secret_endpoint_unbound`,
`endpoint_not_approved`, `secret_initiatives_not_allowed`. A provider's response body, an
SDK message, a host name or a secret name never reaches the browser, the audit trail or a log.

### Validation is a separate workload

The control plane cannot read a connection secret in any configuration mode: its role has no
Secrets Manager permission and it builds no such client. `connection.test`, `.rotate` and
`.targets` invoke a validation function (`deployment/connection_validator.py`), passing only
`{connection_id, expected_revision}`. The function reads the connection record itself, refuses
if it is not at that revision, applies every rule under "Where a credential may be sent", and
returns a result code, the secret's version ID and target names. It writes nothing.

Two functions run that code. `validate-providers` reads Git, Jira and ServiceNow secrets and
has internet egress but no database route. `validate-knowledge` reads knowledge secrets and is
attached to the private subnets with a security group the database admits, with no internet
route.

**A result belongs to the revision it tested.** The control plane stores a result with a write
conditional on that revision. If another administrator changed the connection while the check
ran, the result is discarded (it is never re-applied to the newer record) and the caller gets
`stale_connection`. A failed test leaves the previously validated endpoint as it was.

## Isolation

* A connection's secret document lists `allowed_initiatives`. A test fails
  (`secret_initiatives_not_allowed`) unless the secret allows **every** initiative the
  connection is offered to; a tool call resolves the secret for exactly the calling initiative.
* At use (`ConnectionRuntime`), independently of the binding: the connection must exist, be the
  binding's type, be enabled, be offered to the calling initiative, be read/write for a
  write, and be validated at its current endpoint. The record is read on every call, so
  disabling a connection stops the next call even while its credential is cached.
* **Knowledge retrieval is the same check.** With durable configuration the pgvector adapter
  goes through `ConnectionRuntime` for both the semantic and the BM25 leg. A deployment whose
  configuration is the seed has no connection records and keeps the secret's
  `allowed_initiatives` as its gate. On the control plane's first start with durable
  configuration, each stored knowledge binding whose alias has no connection gets one
  (enabled, read-only, offered to the initiatives already bound to it); existing connections
  are never changed, so a later disable is not undone by a restart. A binding left behind by an administrative mistake therefore cannot reach a connection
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

`initiative.onboard` writes the initiative, its first configuration revision, its directory
entry and the first administrator's membership in **one transaction**. Of concurrent requests
exactly one succeeds; a failed write leaves nothing behind; repeating a request that already
succeeded reports it as done without writing; and a request that differs in any way from what
is stored, including the administrator, is refused with `initiative_exists`.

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

### Approvals

Tool policy still decides `allow`, `deny` or `require_approval`. Approvals are durable in the
operational table (`adapters/approval/dynamodb.py`), so the record a reviewer decides in the
control plane (`approval.*`) is the one a target function checks: an approval-gated operation
runs only when the stored record named by the invocation is approved for exactly that
principal, initiative, operation and target. A runtime naming an approval grants nothing.

### Workspace clone

With durable configuration, a workspace is cloned from the provider its binding's connection
names (`adapters/local_workspace/provider_source.py`), after the same `ConnectionRuntime`
checks. Git receives the credential from a per-clone helper that is removed afterwards; it is
never in the URL, the arguments, the environment or `.git/config`. The clone is shallow, over
HTTPS only, with redirects, hooks and submodules off and pushing disabled.

Git does not do its own DNS lookup. The clone host is resolved once, in the platform, under
the policy the provider API client uses (every address must be public, port 443 only; an
answer that mixes public and internal addresses is refused whole), and Git is told to connect
to exactly those addresses (`http.curloptResolve`, Git 2.37 or newer, as a permanent entry without libcurl's expiring `+` prefix; TLS still verifies the
certificate against the host name). A name that later resolves to an internal address
(rebinding) therefore changes nothing for that clone, and the next clone is a new decision.
The materializer reads `git --version` before the first clone and refuses a Git that would
ignore the option; the agent image build fails on a Git older than 2.37. The capability's
role must be able to read `git-repository` secrets (`agent_secret_types`), and the secret's
`allowed_hosts` must include the Git host (`github.com`, `bitbucket.org`), which differs from
the API host.

## Remaining limitations

* **Requesting an approval.** Approvals are enforced and reviewable, and an agent names the
  newest approved approval linked to its task, but no deployed operation creates the approval
  request for an enterprise tool call yet. Until one does, an approval-gated tool is denied.
* **Tool policy administration.** Tool policies come from the seed (`tool_policies`); with none,
  every enterprise tool is unavailable regardless of what is connected.
* **Human identity.** A principal counts as a person when the deployment's identity provider
  issued the token. The OIDC client must not have a client-credentials grant.
* **Workspace clone.** Runs up to 60 seconds (the process runner's cap) at depth 1. While a
  clone runs, its credential helper is readable by other processes of the same OS user. A
  Bitbucket 403 is reported as a failed clone, not a rejected credential.
* **Deployment status** reports what is configured, not that a provider is reachable; that is
  what `connection.test` is for.
* **Live validation** of every adapter, the Gateway stack and the clone path against real
  tenants: see the setup guide.

Model escalation and conversational orchestration gaps are analysed separately in
[model-escalation-gaps](model-escalation-gaps.md).

## Tests

| Suite | Covers |
| --- | --- |
| `tests/test_console_connections.py` | administration over in-memory and DynamoDB stores: authorization, secret references, validation outcomes, rotation, assignments, concurrency, audit, cross-runtime visibility |
| `tests/test_console_models.py` | model configuration and the Bedrock inventory |
| `tests/test_configuration_dynamodb.py` | durable initiative, membership, platform-admin and model repositories |
| `tests/contracts/test_live_provider_contracts.py` | the five adapters and probes against recorded-shape fixtures; no socket is opened |
| `tests/test_deployment_connections.py` | the deployed composition: bootstrap, validation through the validation functions with a control plane that has no secret store, durable configuration across cold starts, a tool call and an approval-gated call through the Gateway target, the MCP transport |
| `tests/security/test_connection_egress.py` | credentials cannot be redirected: endpoint edits, host rules, DNS answers, redirects, proxies, paths |
| `tests/test_onboarding_durable.py` | onboarding against DynamoDB: one transaction, concurrency, partial failure, recovery |
| `tests/test_hybrid_retrieval.py` | a disabled, unassigned or unvalidated knowledge connection stops semantic and BM25 retrieval with the secret cached |
| `tests/test_approval_dynamodb.py`, `tests/test_provider_git_source.py` | the durable approval store; the provider clone |
| `tests/test_fullstack_world.py` | the composed stack the UI's browser suite runs against |
