# Connections: AWS Resources, Credentials and Setup

What an operator needs to turn on connection and model administration, connect each provider,
and what still has to be checked against real systems. Design:
[`docs/architecture/connections.md`](../architecture/connections.md).

Nothing in this change was deployed or run against a real provider tenant.

## 1. AWS resources

| Resource | Purpose | Status |
| --- | --- | --- |
| Operational DynamoDB table (existing) | Initiatives and revisions, memberships, platform administrators, Resource Bindings, connections, model deployments and their audit log | Existing table and indexes; new item types only. No schema change |
| Secrets Manager secrets `<prefix>/<environment>/connections/<type>/<connection_id>` | One per connection. `<type>` is `git-repository`, `jira`, `servicenow` or `knowledge` | Terraform creates empty containers for the aliases in `connection_secrets`; a new connection needs its alias added there (or the secret created by an operator) |
| Control-plane Lambda role | With `configuration_store = "dynamodb"`: `secretsmanager:GetSecretValue` on `<prefix>/<environment>/connections/*`, `kms:Decrypt` via Secrets Manager, `bedrock:ListFoundationModels`, `bedrock:ListInferenceProfiles` | In Terraform (`control_plane.tf`), only in that mode |
| Control-plane outbound HTTPS | Connection checks call the providers' APIs | The function is not VPC-attached, so it has internet egress. It has **no** route to the knowledge database |
| AgentCore Gateway + invocation table | MCP endpoint for enterprise tools; one-use invocation references | Existing CloudFormation template (`infrastructure/agentcore/gateway.json`, Terraform `enterprise_gateway`); not deployed by default |
| Three Gateway target Lambda functions | Handler `ai_dlc.deployment.gateway_target.handler`, one per `AIDLC_DEPLOY_GATEWAY_TARGET` (`Jira`, `ServiceNow`, `RemoteGit`) | **Not in Terraform yet** (see section 6) |

### Deployment settings

| Variable (Terraform) | Environment variable | Meaning |
| --- | --- | --- |
| `configuration_store` | `AIDLC_DEPLOY_CONFIGURATION_STORE` | `seed` (default, read-only) or `dynamodb` (administered) |
| `platform_admins` | `AIDLC_DEPLOY_PLATFORM_ADMINS` | Subject IDs of the bootstrap platform administrators |
| `connection_hosts` | `AIDLC_DEPLOY_CONNECTION_HOSTS` | Hosts or parent domains a connection URL may use; empty allows any public HTTPS host |
| (not yet in Terraform) | `AIDLC_DEPLOY_GATEWAY_URL`, `AIDLC_DEPLOY_GATEWAY_ID`, `AIDLC_DEPLOY_GATEWAY_TARGETS` (JSON: target name to target ID), `AIDLC_DEPLOY_INVOCATION_TABLE` | The Gateway, for agent runtimes and target functions |
| (not yet in Terraform) | `AIDLC_DEPLOY_GATEWAY_TARGET` | Which target a target function serves |

## 2. Turn on administration

1. Find the subject ID (`sub` claim) of each person who will be a platform administrator.
2. Set `configuration_store = "dynamodb"`, `platform_admins = [...]` and, recommended,
   `connection_hosts = [...]` in the environment's tfvars. Review the plan: it changes the
   control-plane function's environment and adds the three IAM statements above.
3. Apply through the normal deployment procedure
   ([staging-deployment](staging-deployment.md)). On its first start the control plane writes
   the seed's initiatives, memberships, bindings and model deployments to the table once. After
   that the seed never overwrites a stored record: change configuration in the Admin portal.
4. To let someone administer an initiative, the seed's `role_grants` must include
   `initiative_admin` with `initiative.policy.manage` and `initiative.membership.manage`.
   Role grants stay seed configuration.

Rollback: set `configuration_store = "seed"`. Stored configuration stays in the table and is
ignored.

## 3. Connect a provider

For every connection:

1. Choose a connection ID (lowercase, for example `acme-github`). Open **Admin > Connections >
   Add connection** and pick the provider: the form shows the exact secret name.
2. Create that secret in Secrets Manager (add the ID to `connection_secrets` and apply, or
   create it by hand in the same path), then write its value out of band. The document is JSON
   with the provider's fields and the initiatives that may use it:

   ```json
   { "token": "...", "allowed_initiatives": ["travel-platform"] }
   ```

   `allowed_initiatives` must include every initiative the connection will be offered to.
3. Save the connection, press **Test**, then assign it to an initiative's repository, project
   or knowledge source.
4. To rotate: write a new secret version, then press **Rotate credential**. The platform
   re-reads the secret, validates it and records the new version. No restart is needed; running
   workloads pick the new version up when the old credential is refused or their cache expires.

| Provider | Settings | Secret fields | Credential to create | Read-only needs | Read/write adds |
| --- | --- | --- | --- | --- | --- |
| GitHub | API URL (`https://api.github.com`, or `https://<host>/api/v3`), organization or user | `token` | Fine-grained personal access token or GitHub App installation token, restricted to the repositories in scope | Metadata, Contents, Pull requests: read | Contents: write, Pull requests: write |
| GitLab | Instance URL, group or user | `token` | Group or project access token | `read_api`, Reporter | `api`, Developer |
| Bitbucket Cloud | `https://api.bitbucket.org`, workspace | `token`, or `username` + `password` (app password) | Workspace/repository access token, or an app password of a service account | `repository`, `pullrequest` | `repository:write`, `pullrequest:write` |
| Jira Cloud | Site URL (`https://<site>.atlassian.net`) | `username` (service account email), `token` (API token) | API token of a service account | Browse projects | Create, edit and transition issues, add comments |
| ServiceNow | Instance URL (`https://<instance>.service-now.com`) | `username` + `password`, or `client_id` + `client_secret` | Integration user, or an OAuth application (client-credentials grant, with an application user) | Read ACL on `incident` and `sc_request`; REST API access | Create/write ACL on those tables including `comments` and `work_notes` |
| PostgreSQL/pgvector | none | `username`, `password`, `host`, `dbname`, optional `port` | The read-only database role from [knowledge-ingestion](knowledge-ingestion.md) | `SELECT` on the knowledge tables | not applicable (read-only) |

OAuth notes: only ServiceNow uses an OAuth flow (client credentials against
`/oauth_token.do`; requires `glide.oauth.inbound.client.credential.grant_type.enabled` and an
OAuth application user). GitHub App and GitLab/Bitbucket OAuth apps are supported only as far
as supplying a token the operator obtained; the platform does not run an authorization-code
flow or refresh tokens for them. Jira OAuth (3LO) and scoped API tokens are not implemented.

Read/write additionally requires, on the platform side: the connection set to read/write, the
initiative profile's write policy enabled for that integration (and the repository's `access`
for Git), an allowing tool policy, and the caller's role holding the write permission.

## 4. Model configuration

1. In **Admin > Models**, a platform administrator sees what Bedrock offers in the region
   (`model.available`) and registers a deployment for each tier: Haiku-class for `routing`,
   Sonnet-class for `standard_reasoning`, Opus-class for `deep_reasoning`, and a deployment from
   a different provider or family for `independent_reviewer`. A new deployment is disabled
   until enabled.
2. Model access must be enabled for the account in Bedrock, and the agent runtimes' roles must
   be allowed to invoke the registered models (`model_resource_arns` in Terraform). Registering
   a deployment does not grant either.
3. Budgets, quotas, escalation and review policy are saved per initiative on the same screen;
   they are validated and activated as a new configuration revision.

Other runtimes see a registry change on their next read of the registry.

## 5. Onboard an initiative

A platform administrator uses **Admin > Onboard initiative** (`initiative.onboard`): an
Initiative Profile and the subject ID of its first administrator. The profile is validated
first; nothing is created if it has errors. That administrator then adds members and assigns
connections.

## 6. Remaining work before enterprise tools run in AWS

1. **Target functions in Terraform.** Three Lambda functions from the control-plane image with
   the handler `ai_dlc.deployment.gateway_target.handler`, the common `AIDLC_DEPLOY_*`
   variables, `AIDLC_DEPLOY_CONFIGURATION_STORE=dynamodb`, the Gateway variables and their
   `AIDLC_DEPLOY_GATEWAY_TARGET`. Each role: read on the operational table, write for audit
   events, `GetItem`/`PutItem`/`DeleteItem` on the invocation table, `GetSecretValue` on its own
   type's path only, the seed object, and outbound HTTPS.
2. **Gateway stack parameters.** The template takes one runtime role name; there are five agent
   roles. It needs a list, or one shared invoke policy.
3. **Agent runtimes.** Pass the Gateway variables; allow `bedrock-agentcore:InvokeGateway` on
   the Gateway and `PutItem` on the invocation table. The runtimes are VPC-attached: they need
   the AgentCore Gateway VPC endpoint or NAT egress.
4. **Tool policies.** Add `tool_policies` to the seed for each initiative and operation.
5. **A durable approval repository**, or approval-gated operations stay denied at the targets.

## 7. Live validation still required

None of the following has been observed against a real system. Each provider was tested only
against fixtures shaped like its documented responses.

* **AgentCore Gateway**: the MCP `tools/call` request and response shape, SigV4 service name
  (`bedrock-agentcore`), the `<Target>___<tool>` name form, and the metadata the Gateway passes
  to a Lambda target.
* **Secrets Manager / IAM**: the control plane reading a connection secret, and being denied
  outside its path.
* **Bedrock**: `ListFoundationModels` / `ListInferenceProfiles` shapes in the target region.
* **GitHub**: slash-containing branch names in ref paths; compare with `per_page=1` still
  returning `files`; a non-fast-forward ref update answering 422; GitHub Enterprise Server base
  URL; user-owned repository listing.
* **GitLab**: `Authorization: Bearer` for group/project tokens on the target version;
  `X-Next-Page` on branch lists; 400 for an existing branch and 409 for a duplicate merge
  request.
* **Bitbucket**: slash-containing branch names; `diffstat` answering 200 rather than a
  redirect; partial pull-request updates not resetting reviewers; which token kinds can list a
  workspace's repositories.
* **Jira**: `POST /rest/api/3/search/jql` paging (`nextPageToken`, token length), timestamp
  format, `project/search?action=create`.
* **ServiceNow**: `sysparm_display_value=all` shapes, state label versus stored value in
  queries and updates, `sc_request` field names, the client-credentials grant, 401 versus 403
  for ACL denials.
* **pgvector**: validation from a workload that can reach the database.
* **Browser**: the Admin portal against a deployed control plane with real sign-in.
