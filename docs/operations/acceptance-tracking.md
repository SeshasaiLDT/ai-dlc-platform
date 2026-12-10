# Epic AIDLC-11: Acceptance Tracking

Security, Quality & Platform Operations. One row per acceptance criterion: the evidence that satisfies it, and what still depends on something outside this repository.

Status key:

- **Met**: satisfied by what is in the repositories, with the evidence named.
- **Met locally**: shown over local doubles; the same behaviour must still be observed in a deployed environment.
- **Live check**: can only be satisfied by an authorized staging run.
- **Decision**: needs the platform owner's acceptance.
- **Dependency**: blocked on something that does not exist yet.

Nothing has been provisioned in AWS, no DNS record has been changed, and no live load test has been run.

## AIDLC-102 Design AWS deployment and network topology

| Criterion | Status | Evidence |
| --- | --- | --- |
| System/deployment diagram exists | Met | [Topology](../architecture/aws-deployment-topology.md#deployment-diagram) |
| Public/private/outbound network paths are explicit | Met | Topology, "Network paths"; `network.tf` |
| React SPA does not require EC2/Fargate by default | Met | S3 and CloudFront in `edge.tf`; no compute resource serves the console |
| Lambda versus ECS/Fargate criteria are documented | Met | Topology, "Lambda or ECS/Fargate" |
| AgentCore/API/data-store connectivity is documented | Met | Topology, "Private (inside AWS)" and "Identity and trust between components" |
| Compatible with Resource Bindings; credentials and physical routing kept out of agents | Met locally | Topology, "Resource Bindings and physical routing"; `test_connection_details_reach_only_the_database_driver` |

Ready to close once the owner has read decisions D-2 and D-3.

## AIDLC-84 Perform AI-DLC threat model

| Criterion | Status | Evidence |
| --- | --- | --- |
| Covers UI, CloudFront/API boundary, control plane, agents, models, MCP, Git workspaces, DynamoDB, S3, pgvector, external systems | Met, with two parts not assessable | [Threat model](../security/threat-model.md), boundaries B1 to B8. MCP tools and external systems are modelled at contract level only: the connectors do not exist (I-1) |
| Cross-initiative retrieval leakage modelled for shared pgvector instances, tables and HNSW indexes | Met | Threat model T-30 to T-37; `tests/test_pgvector_adapter.py` |
| Resource Binding misuse and unauthorized physical-resource resolution covered | Met | T-40 to T-44; `tests/security/test_secrets_management.py` |
| Outbound paths to Git/Jira/ServiceNow modelled; least-privilege egress defined | Met as design; **Decision** D-2 | T-50 to T-52; topology "Outbound". The stack allows any host on 443 through NAT; a domain allow-list is defined as the target and not built |
| High-risk findings have mitigation tickets or documented acceptance | **Decision** | Threat model "High-risk findings". Three findings need the owner to accept or to file follow-ups: T-22 (D-1), T-50 (D-2), T-37 (D-7). No Jira tickets were created by this work |

Stays open until the owner accepts or files the three high-risk findings.

## AIDLC-85 Implement secrets and credential management

| Criterion | Status | Evidence |
| --- | --- | --- |
| No credentials, RDS endpoints, tokens, passwords or secret values in source, Initiative Profiles or Resource Binding records | Met | `test_tracked_configuration_and_source_hold_no_secret_shaped_values`, `test_profiles_and_seeds_validate_only_aliases`, `test_a_resource_binding_cannot_hold_an_endpoint_or_a_credential` |
| Resource Bindings reference connection/secret aliases, not values | Met | `SecretRef`; `test_a_secret_name_is_derived_from_environment_type_and_alias_only` |
| Runtime identities receive only the secrets required for their initiative/tool workload | Met locally; **Live check** L-4 | `agents.tf` per-capability roles; `test_a_workload_resolves_only_the_binding_types_it_was_composed_with`; `test_only_agents_can_read_connection_secrets_and_only_under_their_environment`. IAM denial is not yet observed in AWS |
| Secrets Manager/IAM integration and rotation behaviour documented and tested | Met locally; **Live check** L-4 | [Secrets and credentials](../security/secrets-and-credentials.md); rotation and denial tests; `test_retrieval_survives_a_database_password_rotation` |
| pgvector, Jira, Git and other enterprise credentials hidden from agents and prompts | Met locally for pgvector; **Dependency** I-1 for the rest | `test_no_prompt_contains_a_credential_a_connection_detail_or_a_bearer_token` |

Stays open for L-4.

## AIDLC-86 Implement prompt/tool injection defenses

| Criterion | Status | Evidence |
| --- | --- | --- |
| Retrieved content cannot silently elevate tool permissions | Met | `tests/security/test_prompt_injection_defenses.py` (three tests named in [the defenses document](../security/prompt-injection-defenses.md)) |
| System/policy instructions are separated from untrusted content | Met | Same; includes the fix that neutralises segment delimiters in the requester's task text |
| High-risk tool actions require independent authorization | Met | `test_a_claimed_approval_in_content_or_arguments_authorizes_nothing`; `tests/security/test_approval_replay.py` |

Ready to close. The residual risk (content influencing conclusions) is decision D-1, tracked under AIDLC-84.

## AIDLC-87 Implement automated test pyramid and CI quality gates

| Criterion | Status | Evidence |
| --- | --- | --- |
| Required tests run automatically before promotion | Met | `.github/workflows/quality-gates.yml`; UI `ci.yml` with the cross-repository suite at a pinned platform revision; [Quality gates](../testing/quality-gates.md) |
| Failed required gates block release | Met for deployment; open item O-2 for merges | `Deploy staging` refuses a commit whose `gate` did not pass. Branch protection is not configured, so a failing gate does not yet block a merge |
| Coverage includes shared SDK and agent contracts | Met | Gate job `sdk`; `test_sdk_package.py`, `test_agent_harness_contracts.py`, `test_capability_contracts.py` |

Ready to close once O-2 is decided.

## AIDLC-88 Implement infrastructure as code and deployment pipeline

| Criterion | Status | Evidence |
| --- | --- | --- |
| Runtime, gateway, storage, networking, policies, observability, frontend delivery and API infrastructure are reproducible | Met as code; **Live check** L-1 | `infrastructure/terraform/platform`; `terraform validate`; read-only plan succeeds; images build and start. Never applied |
| Environment-specific values and Resource Bindings are parameterized | Met | `variables.tf` (account, region, environment, hostname, secret aliases, bucket aliases, models); bindings in the seed |
| Frontend hosting does not require EC2/Fargate | Met | `edge.tf` |
| Control-plane compute can move from Lambda to ECS/Fargate without changing domain contracts | Met | The Lambda adapter wraps the same ASGI application as `adapters/orchestrator/host.py`; topology, "Lambda or ECS/Fargate" |
| Network/egress paths to approved external systems are explicit | Met as design; **Decision** D-2 | `network.tf`; topology "Outbound" |
| Rollback process exists | Met as procedure; **Live check** L-1 | [Staging deployment](staging-deployment.md#rollback); builds deployed by digest and recorded by commit |

Stays open for L-1.

## AIDLC-89 Validate AgentCore runtime isolation and scaling

| Criterion | Status | Evidence |
| --- | --- | --- |
| Capacity assumptions are measured rather than guessed | **Live check** L-2 | Local overhead is measured (`docs/testing/results/local-baseline.json`). No AgentCore capacity is measured; none is assumed |
| Agent runtime failures are isolated | Met locally; **Live check** L-2 | `agent_failure_isolation` workload; separate runtimes and roles in `agents.tf` |
| Long-running behaviour matches task-state/resume design | Met locally; **Live check** L-2 | `persistence`, `cancellation` and `resume` workloads; `test_an_interrupted_step_is_left_uncertain_and_never_sent_again` |

Stays open for L-2.

## AIDLC-90 Perform performance, load, and resilience testing

| Criterion | Status | Evidence |
| --- | --- | --- |
| SLO targets are defined and measured | Defined; measured locally; **Decision** D-6; **Live check** L-3 | `configs/slo/platform-slo.yaml`; `tests/performance`; [results](../testing/performance-and-resilience.md) |
| Dependency slowdown/outage behaviour is tested | Met locally; **Live check** L-3 | `dependency_slowdown` and `dependency_outage` workloads |
| Bottlenecks and required capacity changes are documented | Met for what is known | Performance document, "Bottlenecks and capacity". No capacity change is recommended without staging data |

Stays open for L-3 and D-6.

## AIDLC-91 Create operational runbooks and incident response

| Criterion | Status | Evidence |
| --- | --- | --- |
| Covers agent failure, model outage, MCP/tool outage, auth failure, stuck tasks, bad deployment and data-access incident | Met as written; unrehearsed | [Runbooks](runbooks.md) |
| Escalation ownership and diagnostic steps are defined | Met by role; open item O-1 | Runbooks, "Ownership and escalation". People and contact routes are not assigned |

Ready to close once O-1 is assigned. Each runbook should be corrected after its first real use.

## Live checks remaining

All need explicit authorization for the target account and environment.

| ID | Check | Closes |
| --- | --- | --- |
| L-1 | Apply the stack, deploy a build, pass the smoke test, publish the console, sign in, run one task end to end; then roll back to the previous build and pass the smoke test again | AIDLC-88 |
| L-2 | In staging: concurrent sessions on each runtime; cold-start time; one runtime made unavailable; a plan near the 15-minute limit; session isolation between two users | AIDLC-89 |
| L-3 | `python -m performance --target staging`, and the resilience exercises in the runbooks, with results recorded | AIDLC-90 |
| L-4 | Observe IAM denial for a secret outside an agent's types; rotate the reader credential with tasks in flight; confirm CloudTrail shows only agent roles reading connection secrets | AIDLC-85 |
| L-5 | Console against Cognito: sign-in, sign-out redirect, token expiry handling | AIDLC-88 |
| L-6 | Confirm the AgentCore A2A invocation URL form and that the runtime's own URL reaches the container | AIDLC-88 |

## Integration dependencies

Not in this epic's scope to build. Each fails closed today, and each is referenced from the threat model.

| ID | Missing | Effect today |
| --- | --- | --- |
| I-1 | Jira, ServiceNow and remote Git connectors, and the three AgentCore Gateway target functions | Those tools are not offered. The gateway stack is defined and disabled. Their credentials and egress cannot be assessed |
| I-2 | A Git source for agent workspaces | Implementation and file-level code analysis answer `RUNTIME_CONFIGURATION`; nothing is cloned or written |
| I-3 | Knowledge ingestion pipeline | The retrieval adapter and schema exist; the table is empty until chunks are loaded |
| I-4 | Durable stores for memberships and administration, approvals, tool policy, model registry and the governance ledger | Staging authorization comes from a reviewed seed file. Administration and approval operations answer `*_not_configured`. Budgets are per agent container |
| I-5 | Generator provenance for independent review | Verification fails closed with `independence_unverifiable` where policy requires a different model |
| I-6 | An approved enterprise identity provider | Cognito stands in for prototype staging (D-9) |
| I-7 | Browser full-stack suite hosts two of the five agents | All five hosts are exercised at the deployment-composition level instead (`all_agent_hosts`) |

## Decisions for the platform owner

Defined in the [threat model](../security/threat-model.md#decisions-for-the-platform-owner): D-1 model persuasion, D-2 agent egress, D-3 API reachable outside CloudFront, D-4 token lifetime, D-5 token in the asynchronous queue, D-6 staging SLOs, D-7 shared-table isolation, D-8 who holds the deploy role, D-9 Cognito for staging.

## Open items

| ID | Item | Owner |
| --- | --- | --- |
| O-1 | Assign people and contact routes to the roles in the runbooks | Platform owner |
| O-2 | Require the `gate` and `Python checks` status checks on `develop` in both repositories | Repository owner |
| O-3 | File or accept the three high-risk findings (T-22, T-50, T-37) | Platform owner |
| O-4 | Configure the `staging` GitHub environment, deploy role and variables for the deployment workflow | Repository and account owners |

## Out of scope for this epic

The POS migration, the second pilot initiative, and pilot sign-off.
