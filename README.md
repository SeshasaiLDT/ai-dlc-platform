# AI-DLC Platform

AI-DLC is an initiative-agnostic agent platform for software delivery and operational workflows.

This repository contains:
- backend APIs and control-plane services
- reusable agents
- the shared agent harness / SDK
- A2A contracts
- MCP integration adapters
- model routing
- persistence and workspace state
- AWS infrastructure
- initiative configuration

## Architectural rule

A new initiative must be onboardable without changing shared orchestrator, harness, or capability-agent source code.

## Planned runtime

- AWS Bedrock for model inference
- AWS Bedrock AgentCore Runtime for independently deployable agents
- AgentCore Gateway for governed enterprise tool access where appropriate
- Amazon DynamoDB for operational platform state
- Amazon S3 for canonical artifacts and static UI assets
- Amazon RDS for PostgreSQL + pgvector for semantic retrieval
- Amazon ECR for agent container images
- Amazon CloudFront for frontend delivery
- Amazon API Gateway + Lambda as the preferred initial control-plane/API hosting model
- Route 53 / ACM for DNS and TLS where a custom domain is used
- IAM, Secrets Manager, KMS, CloudWatch, CloudTrail, and VPC controls for security and operations

ECS/Fargate remains an optional compute choice for workloads that materially benefit from persistent container execution. The React/Vite SPA should default to S3 + CloudFront rather than EC2/Fargate.

## Repository boundaries

The UI is maintained separately in `ai-dlc-ui`.

This repository intentionally keeps all backend and agent code together while preserving independent deployment boundaries for each AgentCore runtime.

## Architecture

[Identity, initiative, and resource resolution](docs/architecture/resource-resolution.md)
defines how authenticated users resolve to authorized initiatives and how logical
Jira, knowledge, Git, ServiceNow, and artifact resources resolve to
environment-specific physical resources through the Resource Binding Registry.

[AWS deployment topology](docs/architecture/aws-deployment-topology.md) defines
the preferred AWS service boundaries and identifies which services are core
versus workload-dependent.

## Initiative configuration

The first implemented contract is the versioned Initiative Profile schema. See
[Initiative Profiles](configs/initiatives/README.md) for examples, validation,
and JSON Schema export.

The [Initiative Registry](docs/architecture/initiative-registry.md) is the
application boundary for creating, reading, updating, listing, and disabling
registered profiles. Its current storage and mutation-event adapters are
in-memory implementations for tests and local development.

[Initiative readiness validation](docs/architecture/initiative-validation.md)
checks a validated profile's policy and build consistency and accepts injected
validators for future external resource checks. It runs independently of the
Registry and does not activate an initiative.

[Initiative configuration versioning](docs/architecture/initiative-versioning.md)
retains immutable revision history. Rollback appends a new revision while
preserving previous profiles and lifecycle status.

[Initiative onboarding](docs/architecture/initiative-onboarding.md) composes
profile loading, readiness validation, and Registry creation. It rejects
readiness errors before creating an active registration and revision 1.

[Atlas Travel](docs/architecture/sample-initiative.md) is the canonical
synthetic initiative fixture for future integration tests and demos. It is
separate from the smaller Initiative Profile schema examples.

[Enterprise identity and initiative RBAC](docs/architecture/identity-rbac.md)
defines provider-neutral principals, memberships, explicit grants, and logical
scope narrowing for one selected initiative.

[Authentication integration boundary](docs/architecture/authentication-boundary.md)
defines credential validation and provider-neutral Principal propagation for
backend application calls.

[Centralized authorization service](docs/architecture/authorization-service.md)
defines audited server-side allow/deny decisions for capabilities, tools,
administration, and logical resource targets.

[Tool-permission policy](docs/architecture/tool-permission-policy.md)
defines initiative-specific operation rules layered after base tool authorization.

[Enterprise tool contract](docs/architecture/enterprise-tool-contract.md)
defines logical tool requests, trusted context injection, normalized results,
Jira/ServiceNow operations, and separate remote Git and local workspace domains.
[ADR-004](docs/adr/ADR-004-mcp-tool-boundary.md) records the hybrid MCP,
direct API, and local execution strategy.

[Governed Jira MCP integration](docs/architecture/jira-mcp-integration.md)
defines the implemented Jira request/result models, project-scope gates,
Resource Binding use, provider port, and MCP-facing operation catalog.

[Governed ServiceNow MCP integration](docs/architecture/servicenow-mcp-integration.md)
defines incident/request tool schemas, scoped permission gates, normalized
results, Resource Binding use, and the MCP-facing operation catalog.

[Governed remote Git provider integration](docs/architecture/git-provider-integration.md)
defines logical repository tools for remote metadata, branches, diffs, and pull
requests, with provider selection and separate local workspace boundaries.

[Local code workspace toolset](docs/architecture/local-workspace-toolset.md)
defines task-scoped checkout, status, diff, patch, build, test, commit, and
cleanup operations with a trusted handoff to remote Git.

[AgentCore enterprise Gateway](docs/architecture/agentcore-gateway.md)
defines the derived tool catalog, initiative-aware discovery, trusted dispatch,
and [CloudFormation stack](infrastructure/agentcore/README.md).

[Human approval policy engine](docs/architecture/human-approval.md)
defines durable approval state, authorized human decisions, and the execution gate.

[Authorization regression tests](docs/testing/authorization-regression.md)
exercise cross-initiative isolation, tool delegation, approval replay, and audit
failure behavior in the full CI test suite.

[Integration contract tests](docs/testing/integration-contract-tests.md)
exercise the shared enterprise trust/error contract, Gateway correlation and IaC,
and local-workspace commit handoffs without production or network dependencies.

## Workspace, state and observability

[Operational state model](docs/architecture/operational-state-model.md)
defines the workspace, session, task, plan, execution, artifact and audit
entities, their access patterns, and the single DynamoDB table
([generated definition](infrastructure/dynamodb/README.md)) that stores them.
Every key is initiative scoped.

[Workspace persistence service](docs/architecture/workspace-persistence.md)
defines the authorized workspace, session and task-history operations, their
conditional-write and pagination rules, and the DynamoDB adapter with an
injected client.

[Durable task execution state](docs/architecture/durable-task-execution.md)
moves the AIDLC-57 execution contracts onto shared DynamoDB state, offloads
large step payloads to S3, and links workspace tasks to plans and executions.

The [artifact and evidence registry](docs/architecture/artifact-registry.md)
keeps immutable artifact metadata, provenance and lineage in DynamoDB and
canonical bodies in S3, resolved only through Resource Bindings.

[Distributed tracing and correlation](docs/architecture/tracing.md) describes
the identifiers, span sources, redaction rules, structured logs and the
UI-facing `task.trace` contract.

[Platform metrics](docs/architecture/platform-metrics.md) lists the metric
catalog, the platform/dependency failure classification, the authorization
boundary, and the generated (not deployed) CloudWatch dashboard and alarm
definitions in `infrastructure/observability/`.

[Audit trail](docs/architecture/audit-trail.md) describes the append-only audit
events committed with workspace, task, execution and artifact changes, the
redaction policy, and the storage controls a deployment still has to provide.

[Knowledge topology](docs/architecture/knowledge-topology.md) is the design for
pgvector layouts behind Resource Bindings, the chunk metadata model and the
retrieval port. The pgvector adapter (`ai_dlc.adapters.knowledge`) implements
the port and is tested against a database double.

[Knowledge ingestion](docs/operations/knowledge-ingestion.md) is a separate Lambda
function that chunks code and documents uploaded to S3, embeds them with Cohere
Embed v4 on Amazon Bedrock and publishes them atomically to the same pgvector
table. It is tested offline and against local PostgreSQL with pgvector, and has
not been deployed.

[Hybrid knowledge retrieval](docs/operations/hybrid-retrieval.md) adds opt-in
BM25 search, rank fusion and Bedrock reranking to the same port; it is tested
on PostgreSQL with pgvector and has not been deployed.

## Security, quality and operations

Epic AIDLC-11. Nothing described here has been applied to an AWS account; see
[acceptance tracking](docs/operations/acceptance-tracking.md) for what is met,
what is shown only over local doubles, and which live checks remain.

- [Threat model](docs/security/threat-model.md), [secrets and credentials](docs/security/secrets-and-credentials.md)
  and [prompt and tool injection defenses](docs/security/prompt-injection-defenses.md).
- Staging infrastructure as Terraform in `infrastructure/terraform/platform`, wrapping the
  existing CloudFormation templates; images in `infrastructure/images`; the composition
  that runs on AWS in `src/ai_dlc/deployment`.
- [Staging deployment, smoke test and rollback](docs/operations/staging-deployment.md) and
  [runbooks](docs/operations/runbooks.md).
- [Quality gates](docs/testing/quality-gates.md) and
  [performance and resilience](docs/testing/performance-and-resilience.md).
