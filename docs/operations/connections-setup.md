# Connections: AWS Resources, Credentials and Setup

What an operator needs to turn on connection and model administration, connect each provider,
and what still has to be checked against real systems. Design:
[`docs/architecture/connections.md`](../architecture/connections.md).

Nothing here was deployed, planned against an account, or run against a real provider tenant.

## 1. AWS resources

All in `infrastructure/terraform/platform`. Nothing below is created with the default
`configuration_store = "seed"`.

| Resource | Purpose | Terraform |
| --- | --- | --- |
| Operational DynamoDB table (existing) | Initiatives and revisions, memberships, platform administrators, Resource Bindings, connections, model deployments, tool approvals, audit | Existing table and indexes; new item types only |
| Secrets Manager secrets `<prefix>/<environment>/connections/<type>/<connection_id>` | One per connection. `<type>` is `git-repository`, `jira`, `servicenow` or `knowledge` | Empty containers for the aliases in `connection_secrets`; a new connection needs its alias added there (or the secret created by an operator) |
| Control-plane role | `lambda:InvokeFunction` on the two validation functions; `bedrock:ListFoundationModels`, `bedrock:ListInferenceProfiles`. **No Secrets Manager permission** | `control_plane.tf` |
| `<name>-validate-providers` | Tests GitHub, GitLab, Bitbucket, Jira and ServiceNow connections. Reads those three secret types and connection records. Not in the VPC: internet egress, no database route | `connections.tf` |
| `<name>-validate-knowledge` | Tests pgvector connections. Reads knowledge secrets and connection records. In the private subnets; its security group reaches only the database, the interface endpoints and DynamoDB | `connections.tf` |
| `<name>-target-jira`, `-target-servicenow`, `-target-git` | AgentCore Gateway targets, one secret type each. Read configuration and approvals, write audit events, consume invocation records | `connections.tf`, with `enterprise_tools_enabled = true` |
| AgentCore Gateway, its three targets, the invocation table, runtime and target policies | MCP endpoint for enterprise tools; one-use invocation references shared by runtimes and targets | CloudFormation stack `<name>-enterprise-gateway` (`infrastructure/agentcore/gateway.json`), owned by `connections.tf` |
| SSM parameter `/aidlc/<environment>/enterprise-gateway` | Gateway URL, ID, target IDs and invocation table name, read by the target functions at cold start. Not secret | `connections.tf` |

All five functions run the control-plane image with a different handler
(`ai_dlc.deployment.connection_validator.handler`, `ai_dlc.deployment.gateway_target.handler`),
so publishing that image is the only build step.

### Deployment settings

| Variable (Terraform) | Environment variable | Meaning |
| --- | --- | --- |
| `configuration_store` | `AIDLC_DEPLOY_CONFIGURATION_STORE` | `seed` (default, read-only) or `dynamodb` (administered) |
| `platform_admins` | `AIDLC_DEPLOY_PLATFORM_ADMINS` | Subject IDs of the bootstrap platform administrators |
| `connection_hosts` | `AIDLC_DEPLOY_CONNECTION_HOSTS` | Self-hosted provider hosts (or parent domains) this deployment approves. Each provider's own service is always allowed for that provider; any other host is refused |
| `enterprise_tools_enabled` | (creates the Gateway and targets) | Needs `configuration_store = "dynamodb"` and `enable_nat_egress = true` |
| `enterprise_gateway_url` | `AIDLC_DEPLOY_GATEWAY_URL` | Only to override the endpoint derived from the Gateway ID |
| `agent_secret_types` | (IAM) | Add `"git-repository"` to a capability that clones repositories into a workspace |
| (set by Terraform) | `AIDLC_DEPLOY_CONNECTION_VALIDATOR`, `AIDLC_DEPLOY_KNOWLEDGE_VALIDATOR` | The validation functions the control plane invokes |
| (set by Terraform) | `AIDLC_DEPLOY_GATEWAY_ID`, `AIDLC_DEPLOY_GATEWAY_TARGETS`, `AIDLC_DEPLOY_INVOCATION_TABLE` | The Gateway, for agent runtimes and the control plane's status |
| (set by Terraform) | `AIDLC_DEPLOY_GATEWAY_TARGET`, `AIDLC_DEPLOY_GATEWAY_PARAMETER` | Which target a target function serves, and where it reads the Gateway's identifiers |
| (set by Terraform) | `AIDLC_DEPLOY_VALIDATOR_SCOPE` | `providers` or `knowledge` |

## 2. Turn on administration

1. Find the subject ID (`sub` claim) of each person who will be a platform administrator.
2. Set `configuration_store = "dynamodb"`, `platform_admins = [...]` and, recommended,
   `connection_hosts = [...]` (self-hosted instances only) in the environment's tfvars. Review
   the plan: it adds the two validation functions and changes the control-plane function's
   environment and policy.
3. Apply through the normal deployment procedure
   ([staging-deployment](staging-deployment.md)). On its first start the control plane writes
   the seed's initiatives, memberships, bindings and model deployments to the table once. After
   that the seed never overwrites a stored record: change configuration in the Admin portal.
   The same start creates a connection record for every stored knowledge binding that has
   none, so retrieval keeps working; until the control plane has started once in this mode,
   agents refuse knowledge queries (`connection_not_found`).
4. To let someone administer an initiative, the seed's `role_grants` must include
   `initiative_admin` with `initiative.policy.manage` and `initiative.membership.manage`.
   Role grants stay seed configuration.

Rollback: set `configuration_store = "seed"`. Stored configuration stays in the table and is
ignored.

**Upgrading a deployment that already has connections:** every HTTP connection's secret needs
`allowed_hosts` added, and every connection must be tested once (the Admin portal marks them
"Test required"). Until both are done its tool calls are refused.

## 3. Connect a provider

For every connection:

1. Choose a connection ID (lowercase, for example `acme-github`). Open **Admin > Connections >
   Add connection** and pick the provider: the form shows the exact secret name.
2. Create that secret in Secrets Manager (add the ID to `connection_secrets` and apply, or
   create it by hand in the same path), then write its value out of band. The document is JSON
   with the provider's fields and the initiatives that may use it:

   ```json
   {
     "token": "...",
     "allowed_initiatives": ["travel-platform"],
     "allowed_hosts": ["api.github.com", "github.com"]
   }
   ```

   `allowed_initiatives` must include every initiative the connection will be offered to.
   `allowed_hosts` (required for every provider except pgvector) lists the exact hosts this
   credential may be sent to: the API host in the connection's URL and, for a Git connection
   whose repositories are cloned into workspaces, the Git host (`github.com`, `bitbucket.org`;
   GitLab uses one host for both). The credential is never sent anywhere else, whatever the
   connection's URL is later changed to.
3. Save the connection and press **Test**. A connection is not used until a test of it
   succeeds, and must be tested again whenever its settings change. Then assign it to an
   initiative's repository, project or knowledge source.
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
first; nothing is created if it has errors. The initiative and its administrator are created
together or not at all; repeating the same request after an uncertain failure is safe, and a
request naming a different administrator for an existing initiative is refused. That
administrator then adds members and assigns connections.

## 6. Turn on enterprise tools

1. Set `enterprise_tools_enabled = true` and `enable_nat_egress = true`. The agent runtimes are
   in private subnets and reach the Gateway endpoint, and Git hosts for workspace clones, over
   HTTPS through the NAT gateway. Review the plan: three target functions, the Gateway stack,
   the parameter, and new environment variables on the agent runtimes and control plane.
2. Add `tool_policies` to the seed for each initiative and operation. With none, every
   enterprise tool is denied whatever is connected.
3. For workspace clones, add `"git-repository"` to `agent_secret_types` for the capabilities
   that clone (normally `implementation`), and list the Git host in each Git secret's
   `allowed_hosts`.
4. To let reviewers decide approvals, the seed's `role_grants` must give a role
   `initiative.approval.manage`. The identity provider's client must be an interactive sign-in
   client with no client-credentials grant: a token it issues is treated as a person's.
5. **Admin > Connections** shows a deployment status section (`platform.status`) listing what
   is wired: provider and knowledge validation, the Gateway and each target, workspace Git,
   durable approvals and the model inventory, with connection counts by health.

Known gaps are listed under "Remaining limitations" in the
[design](../architecture/connections.md#remaining-limitations).

## 7. Live validation still required

None of the following has been observed against a real system. Each provider was tested only
against fixtures shaped like its documented responses.

* **AgentCore Gateway**: the MCP `tools/call` request and response shape, SigV4 service name
  (`bedrock-agentcore`), the `<Target>___<tool>` name form, and the metadata the Gateway passes
  to a Lambda target.
* **Gateway stack**: `terraform validate` passes and the template is generated from the tool
  catalog, but the stack has never been created. To confirm: the `CommaDelimitedList` of five
  role names on an `AWS::IAM::Policy`, creating a Gateway target for a function, the derived
  endpoint `https://<gateway-id>.gateway.bedrock-agentcore.<region>.amazonaws.com/mcp`
  (override with `enterprise_gateway_url` if it differs), and the runtimes reaching it
  through NAT.
* **Validation functions**: each reading only its own secret types and being denied others;
  the control plane being denied every secret; the knowledge validator reaching the database
  and nothing on the internet; the `dynamodb:LeadingKeys` condition admitting `GetItem` on
  connection records; the knowledge validator verifying the database certificate (the
  control-plane image carries the Amazon RDS CA bundle next to the system CAs).
* **Gateway target functions**: DynamoDB access limited by `dynamodb:LeadingKeys` to
  configuration and approval reads and audit writes; writes to anything else (memberships,
  initiative configuration, connections, approval decisions) denied. Confirm with the IAM
  policy simulator that `PutItem` on `INIT#<id>#MEMBERS` is denied and on `INIT#<id>#AUDIT#<day>`
  allowed, and that the conditions behave as intended with `TransactWriteItems` (denied).
* **Workspace clone**: an authenticated HTTPS clone per provider, a 401 triggering the rotation
  retry, the image's `/bin/sh` and Git accepting the credential helper, and 60 seconds being
  enough for the repositories in scope.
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
* **Browser**: the Admin portal against a deployed control plane with real sign-in.
