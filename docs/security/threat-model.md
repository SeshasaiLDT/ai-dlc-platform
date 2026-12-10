# AI-DLC Threat Model

Status: First edition for the staging topology (AIDLC-84). Reviewed against the code and infrastructure on this branch. It has not been reviewed by a security team, and no control here has been observed in a deployed environment.

Scope: the [staging topology](../architecture/aws-deployment-topology.md). Method: per trust boundary, what an attacker on the less-trusted side can try, what stops it, and what evidence shows the control works. Risk is likelihood times impact, each low, medium or high, before and after the controls that exist today.

## Assets

| Asset | Why it matters |
| --- | --- |
| Initiative content: knowledge chunks, artifacts, task history | Confidential to an initiative's members. Cross-initiative disclosure is the central risk of a shared platform. |
| Connection credentials: database reader, future Git, Jira and ServiceNow tokens | Grant direct access to enterprise systems outside the platform's authorization. |
| User tokens | Carry a user's authority for up to an hour. |
| Authority to write: commits, tickets, approvals | Changes to source and records that others trust. |
| Seed document: memberships, role grants, bindings, model deployments | Whoever can change it can grant themselves anything. |
| Audit trail | The record relied on after an incident. |
| Model spend | A budget someone else can burn. |

## Trust boundaries

```mermaid
flowchart TB
  subgraph untrusted[Untrusted]
    net([Internet])
    content[[Repository, ticket, document<br/>and tool content]]
    model[[Model output]]
  end
  subgraph user[Authenticated user]
    browser[Console in the browser]
  end
  subgraph platform[Platform, trusted code]
    cp[Control plane]
    agent[Capability agent host]
    tools[Tool boundary:<br/>policy, approval, scope]
  end
  subgraph data[Data plane]
    state[(DynamoDB, S3)]
    kb[(pgvector)]
    secrets[(Secrets Manager)]
  end
  ext[External systems]

  net -- B1 --> browser
  browser -- B2: token --> cp
  cp -- B3: caller's token --> agent
  agent -- B4: prompt --> model
  model -- B4: proposed action --> agent
  agent -- B5 --> tools
  tools -- B6: bound query --> kb
  tools -- B6 --> state
  tools -- B7: resolved alias --> secrets
  tools -- B8: egress --> ext
  content -- B4: as data --> agent
```

| Boundary | Less trusted side | What crosses |
| --- | --- | --- |
| B1 Internet to console | Anyone | Static files |
| B2 Browser to API | A signed-in user, or someone with a stolen or forged token | Operations with a bearer token |
| B3 Control plane to agent | A caller who reaches an agent endpoint directly | A2A messages with a bearer token |
| B4 Agent to model and back | The model, and all content it reads | Prompts out; proposed tool calls and conclusions back |
| B5 Agent loop to tools | The agent loop acting on model output | Tool name and arguments |
| B6 Tools to data stores | A tool call shaped by untrusted input | Queries and object keys |
| B7 Tools to secrets | A binding or alias chosen to reach another secret | Secret names |
| B8 Platform to external systems | The external system and the network path | HTTPS requests with enterprise credentials |

## Threats and controls

Evidence names tests on this branch. "Local" means the control is shown over doubles; "staging" means it still has to be observed in a deployed environment.

### B1, B2: console, CloudFront and API

| ID | Threat | Controls | Evidence | Residual |
| --- | --- | --- | --- | --- |
| T-01 | Forged, expired or wrong-audience token accepted | RS256 only, key ID required, keys only from the configured JWKS URL, issuer, client, expiry and subject checked; checked at API Gateway and again in the function | `test_oidc_authentication.py` (34 cases), `test_deployment_composition.py::test_identity_attached_by_the_gateway_is_ignored...` | Low |
| T-02 | Privilege taken from token claims (groups, roles, unverified email) | Claims grant nothing; membership and roles come only from the seed; unverified email dropped | `test_a_valid_token_becomes_a_principal_with_only_normalized_fields`, `tests/security/test_privilege_escalation.py` | Low |
| T-03 | Client-side route guard treated as authorization | Every operation is authorized server-side; the console holds no privileged credential | `test_membership_and_roles_from_the_seed_decide...`, UI full-stack suite | Low |
| T-04 | Stored content rendered as script in the console | Artifact content rendered as text; content security policy forbids inline and third-party script | UI tests; CSP in `edge.tf` | Low. CSP is unobserved until staging. |
| T-05 | Token theft from the browser | Short access tokens (60 min), PKCE, no client secret, CSP, HSTS, `no-store` on API responses | `test_the_adapter_decodes_a_base64_body_and_never_caches_a_response` | Medium. A stolen token works until it expires; see D-4. |
| T-06 | Direct calls to the API Gateway endpoint bypass CloudFront protections (WAF) | Same token checks apply; throttling at the stage | `control_plane.tf` | Medium if a WAF is ever relied on. D-3. |
| T-07 | Request flood or model-spend exhaustion | API throttling (50 rps, burst 100); per-task iteration ceilings; model budgets and quota in governance | `test_injected_text_cannot_make_a_read_only_agent_exceed_its_iteration_limits`, `test_model_governance.py` | Medium. No per-user rate limit; the governance ledger is in memory per runtime (dependency I-4). |

### B3: control plane to agents

| ID | Threat | Controls | Evidence | Residual |
| --- | --- | --- | --- | --- |
| T-10 | Calling an agent endpoint directly to skip the control plane | AgentCore JWT authorizer; agent validates the token; trust resolver requires a known platform execution for that caller and initiative | `test_every_capability_host_serves_the_agentcore_a2a_contract` (401), `test_capability_hosting.py` | Low |
| T-11 | Control plane acting with more authority than the user | Only the caller's own token is forwarded; no service identity stands in for a user | `test_the_detached_event_carries_only_the_request_and_the_callers_own_token` | Low |
| T-12 | Token exposed in a queued asynchronous event | The detached event stays inside Lambda's encrypted internal queue for at most five minutes; retries are off; the token is never logged | `test_connection_details_reach_only_the_database_driver` (no `eyJ` in output) | Medium. A token at rest, briefly. D-5. |
| T-13 | One agent's failure or compromise spreading to others | Separate runtimes, separate IAM roles, per-capability secret access, health-gated dispatch | `agent_failure_isolation` workload, `agents.tf` | Low locally; staging |

### B4, B5: models, prompts and tools

| ID | Threat | Controls | Evidence | Residual |
| --- | --- | --- | --- | --- |
| T-20 | Injected text in a ticket, file or document makes the agent call a write tool | The tool list is fixed per capability in code; unknown tools are refused; writes need tool policy and a recorded human approval checked at the tool boundary | `tests/security/test_prompt_injection_defenses.py` | Low for permission elevation |
| T-21 | Content forges a system or policy section in the prompt | Segment delimiters are neutralised in every untrusted segment and in the requester's task text; policy text comes only from code and configuration | `test_retrieved_text_cannot_forge_an_instruction_segment`, `test_the_requesters_text_cannot_forge_a_platform_segment_either` | Low |
| T-22 | Injected text steers conclusions (wrong findings, biased review) | Evidence citations are checked; verification runs on an independent model where policy requires; a human approves writes | `test_independent_review.py`, `test_verification_agent.py` | **High.** No control makes a model immune to persuasion. Outputs are advice until a human accepts them. D-1. |
| T-23 | Model claims an approval or passes one as an argument | Approval is a server-side record tied to the exact action; arguments are schema-checked and unknown fields refused | `test_a_claimed_approval_in_content_or_arguments_authorizes_nothing`, `tests/security/test_approval_replay.py` | Low |
| T-24 | Tool arguments choose the initiative, identity or filters | Scope comes from the trusted context, never from arguments | `test_tool_arguments_cannot_choose_the_initiative_the_identity_or_the_filters` | Low |
| T-25 | Secrets or connection details reach a prompt | Secrets are resolved inside adapters and are opaque objects; prompts are built from logical names | `test_no_prompt_contains_a_credential_a_connection_detail_or_a_bearer_token` | Low |
| T-26 | Model provider retains or trains on content | Bedrock in the customer's account; no third-party model endpoint | Configuration | Low; subject to the organisation's Bedrock terms |

### B6: knowledge retrieval and shared vector stores

One table and one HNSW index may hold several initiatives (`filtered_shared_location`). The index itself has no notion of tenancy, so isolation rests on the query and on checks around it.

| ID | Threat | Controls | Evidence | Residual |
| --- | --- | --- | --- | --- |
| T-30 | A query returns another initiative's chunks from a shared table | `initiative_id` and `knowledge_source_id` are mandatory, bound parameters in `WHERE`, placed before the vector ordering; a statement without the initiative filter is never built | `test_pgvector_adapter.py::test_another_initiatives_rows_in_the_same_table_are_never_returned`, `test_a_query_without_an_initiative_filter_is_never_built` | Low locally; staging |
| T-31 | The database ignores or mis-applies a filter | Every returned row's metadata is re-checked; one mismatch voids the whole result with `knowledge_isolation_violation` | `test_a_row_the_store_returns_outside_the_filters_voids_the_whole_result` | Low |
| T-32 | Approximate search with a selective filter returns fewer rows, tempting a wider search | `hnsw.iterative_scan = strict_order` keeps scanning within the filter; there is no fallback that drops filters | `test_each_query_is_read_only_bounded_and_closes_its_connection` | Low. Recall under real data volumes is a staging measurement. |
| T-33 | Caller widens the search through filters, source names or path patterns | Reserved filter keys are refused; sources must belong to the caller's initiative; `LIKE` wildcards are escaped | `test_a_caller_cannot_widen_the_search...`, `test_values_are_always_bound_parameters...` | Low |
| T-34 | SQL injection through table, namespace or column names | Identifiers must match a plain-name pattern and are quoted; all values are parameters | `test_identifiers_that_are_not_plain_names_are_refused` | Low |
| T-35 | Timing or result-count side channel reveals another initiative's data | Filters apply before ordering, so other rows do not influence results; latency can still vary with index size | None | Low. Accepted. |
| T-36 | Poisoned content is ingested and later retrieved as trusted | Retrieved text is always marked untrusted; provenance columns record source revision and ingestion | Prompt tests; schema | Medium. No ingestion pipeline exists yet to review (I-3). |
| T-37 | A compromised agent role reads the whole table directly | The reader role is read-only on one schema; in a shared table it can read every initiative's rows | `knowledge.sql` | **High for shared tables.** Database-enforced isolation needs row-level security with a per-initiative role or session setting, or separate locations. D-7. |

### B6, B7: Resource Bindings, state and secrets

| ID | Threat | Controls | Evidence | Residual |
| --- | --- | --- | --- | --- |
| T-40 | A binding carries an endpoint, ARN, connection string or SQL | Binding models accept only alias-shaped names and plain identifiers | `test_a_resource_binding_cannot_hold_an_endpoint_or_a_credential`, `test_a_seed_cannot_carry_an_endpoint_a_locator_or_sql` | Low |
| T-41 | An alias is crafted to reach a secret outside the environment (`../production/...`) | Alias pattern check before any read; IAM allows only `<prefix>/<environment>/connections/<type>/*` | `test_an_alias_cannot_address_a_secret_outside_its_own_path`, `test_only_agents_can_read_connection_secrets...` | Low |
| T-42 | A binding points one initiative at another's dedicated connection | A secret may list `allowed_initiatives`; resolution for any other initiative is refused | `test_a_dedicated_connection_is_refused_to_another_initiative...` | Low when the list is set. It is optional; the bootstrap script does not set it for the shared store. |
| T-43 | An agent resolves a binding type it has no business using | Each workload is composed with the binding types it may resolve, and its IAM role allows only those paths | `test_a_workload_resolves_only_the_binding_types_it_was_composed_with` | Low |
| T-44 | Whoever edits the seed grants themselves access | The seed is read from one S3 key; only the deploy role writes it; changes are visible in CloudTrail and S3 versions | `storage.tf`, `agents.tf` | Medium. Staging authorization is a file, not an administered store (I-4). D-8. |
| T-45 | Secrets in source, state, logs or errors | Terraform never holds a value; the master password is RDS-managed; errors omit names and SDK messages; a repository scan runs in CI | `tests/security/test_secrets_management.py` | Low |
| T-46 | A rotated or revoked credential keeps working from cache | Five-minute cache; one re-read on rejection; denial is never cached as success | `test_a_rotated_credential_is_picked_up_on_rejection_exactly_once`, `test_retrieval_survives_a_database_password_rotation` | Low. Up to five minutes of use after a rotation that keeps the old password valid. |
| T-47 | Cross-initiative access to operational state or artifacts | Authorization on every read; initiative in every key; S3 keys derived from trusted context | `tests/security/test_cross_initiative_isolation.py` | Low |
| T-48 | Audit trail altered or silently dropped | Append-only records with conditional writes; security-relevant operations fail closed when audit cannot be written | `tests/security/test_security_audit_fail_closed.py` | Low. A principal with table write access could still delete items; point-in-time recovery limits loss. |

### B8: network and external systems

| ID | Threat | Controls | Evidence | Residual |
| --- | --- | --- | --- | --- |
| T-50 | A compromised or misled agent sends data to an arbitrary host | No shell or HTTP tool is offered to any agent; build and test run only commands named in the trusted Initiative Profile; egress is 443 only | `test_local_workspace.py`, `network.tf` | **High once NAT egress is on.** Any host on 443 is reachable from the agent's network, including by a profile's build command. D-2. |
| T-51 | Server-side request forgery to the instance metadata service or internal addresses | Agents make no requests to caller-supplied URLs; AgentCore runtimes are not EC2 instances | Design | Low |
| T-52 | Enterprise credentials used beyond a user's own access in Git, Jira or ServiceNow | Connectors are not built. The contract requires per-operation authorization and approval for writes | `tests/contracts/` | Open until the connectors exist (I-1) |
| T-53 | Database reachable from outside the agents | No public endpoint; one security-group rule; TLS required | `database.tf`, `network.tf` | Low |
| T-54 | The Data API is used to read knowledge directly | Requires IAM permission on the cluster and on the master secret; calls are in CloudTrail | `database.tf` | Medium. Whoever holds the deploy role can read all knowledge. D-8. |

## High-risk findings

| Finding | Risk today | Mitigation | Status |
| --- | --- | --- | --- |
| T-22 Persuasion of model conclusions | High | Human approval for writes; independent verification; evidence citation checks. No further technical fix is proposed | Needs acceptance: D-1 |
| T-50 Unrestricted outbound HTTPS from agents | High once NAT is on; none with `enable_nat_egress = false` | Domain allow-list with Network Firewall or an egress proxy, added with the first external connector | Needs decision: D-2. Follow-up ticket to create |
| T-37 Shared-table isolation enforced only by the application | High for initiatives of different sensitivity | Row-level security, or separate locations per sensitivity class | Needs decision: D-7. Follow-up ticket to create |
| T-52 External-system authorization | Not assessable | Threat-model each connector when it is built | Blocked on I-1 |

No mitigation tickets have been created in Jira by this work. The follow-ups above are listed in [acceptance tracking](../operations/acceptance-tracking.md) for the owner to file or accept.

## Decisions for the platform owner

| ID | Decision | Options | Recommendation |
| --- | --- | --- | --- |
| D-1 | Accept that model outputs can be steered by content, and that the control is human approval of writes | Accept; or restrict agents to curated sources only | Accept for staging, with writes always requiring approval |
| D-2 | Outbound network policy for agents | (a) No internet route until connectors exist, with a private path to the identity provider; (b) NAT with any-host 443, as coded; (c) NAT plus Network Firewall domain allow-list | (b) for prototype staging with no external credentials stored; (c) before any Git, Jira or ServiceNow credential is added |
| D-3 | Should the API be reachable only through CloudFront | Leave as is; or add a CloudFront-to-origin secret header check and disable the default endpoint | Leave for staging; revisit if a WAF is required |
| D-4 | Token lifetime and revocation | 60-minute access tokens as coded; shorter tokens; or a revocation check per request | 60 minutes for staging |
| D-5 | A user token held in the asynchronous queue for up to five minutes | Accept; or move detached drives to SQS with KMS and a short-lived platform-issued delegation token | Accept for staging; revisit with ECS or SQS |
| D-6 | The staging service-level objectives in `configs/slo/platform-slo.yaml` | Agree, or amend | Agree as starting values and revise after the first measured run |
| D-7 | Isolation for shared vector tables | Application filters only, as coded; row-level security; separate tables or instances per sensitivity | Application filters for initiatives of the same sensitivity; separate locations otherwise |
| D-8 | Who may hold the deploy role, which can change the seed and read knowledge through the Data API | Named individuals; CI only with environment approval | CI only, with required reviewers on the `staging` environment |
| D-9 | Cognito as the staging identity provider | Cognito, as coded; an approved enterprise provider | Cognito for prototype staging only |

## Assumptions

- The AWS account, its root access and its organization policies are trusted.
- Bedrock and AgentCore enforce the isolation they document between runtimes and sessions. This has not been tested here; it is a staging check in AIDLC-89.
- Members of an initiative are trusted with that initiative's content.
- The seed and the Terraform variables are reviewed before they are applied.

## Review triggers

Revisit this model when any connector to Git, Jira or ServiceNow is built, when an ingestion pipeline is added, when the control plane moves off Lambda, when administration becomes a live store rather than a seed, and after the first staging run.
