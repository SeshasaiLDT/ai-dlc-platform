# AWS Deployment Topology

Status: Implemented as infrastructure code for staging (`infrastructure/terraform/platform`). Not yet applied to any account. Decisions that need the platform owner's acceptance are listed in the [threat model](../security/threat-model.md#decisions-for-the-platform-owner).

This document is the design the staging stack implements (AIDLC-102). The [threat model](../security/threat-model.md) analyses it; the [staging deployment guide](../operations/staging-deployment.md) deploys it.

## Deployment diagram

```mermaid
flowchart LR
  user([Browser])

  subgraph edge[Public edge]
    cf[CloudFront<br/>TLS, security headers,<br/>optional WAF]
    idp[OIDC provider<br/>Cognito for prototype staging]
  end

  subgraph regional[Regional services, no VPC]
    ui[(S3 console bucket<br/>private, OAC)]
    api[API Gateway HTTP API<br/>JWT authorizer]
    fn[Lambda control plane<br/>container image]
    ddb[(DynamoDB<br/>operational state)]
    s3[(S3 payloads<br/>and artifacts)]
    cfg[(S3 seed document)]
    br[Bedrock<br/>models, embeddings]
    sm[Secrets Manager<br/>connection secrets]
    ecr[(ECR images)]
    cw[CloudWatch, CloudTrail]
  end

  subgraph ac[Bedrock AgentCore Runtime]
    a1[investigation]
    a2[change impact]
    a3[code analysis]
    a4[implementation]
    a5[verification]
  end

  subgraph vpc[VPC, private subnets]
    eni[Agent network interfaces<br/>security group: agents]
    vpce[VPC endpoints<br/>S3, DynamoDB, ECR, Logs,<br/>Secrets Manager, Bedrock]
    db[(Aurora PostgreSQL<br/>pgvector, no public endpoint)]
    nat[NAT gateway<br/>optional]
  end

  ext[Git, Jira, ServiceNow<br/>not connected yet]

  user -- HTTPS --> cf
  user -- sign-in, PKCE --> idp
  cf -- static files --> ui
  cf -- /invocations, /ping --> api --> fn
  fn --> ddb
  fn --> s3
  fn --> cfg
  fn -- A2A over HTTPS,<br/>caller's bearer --> ac
  ac --- eni
  eni --> vpce
  eni -- 5432 --> db
  eni -. 443 .-> nat -.-> ext
  nat -. signing keys .-> idp
  vpce --> ddb & s3 & br & sm & ecr & cw
```

## Components and why

| Concern | Service | Notes |
| --- | --- | --- |
| Console | S3 (private) behind CloudFront with origin access control | Static files only. No EC2, ECS or Fargate is involved in serving the React build. |
| API | API Gateway HTTP API, Lambda (container image, arm64) | The function hosts the same ASGI control plane used locally, behind `ai_dlc.adapters.orchestrator.lambda_handler`. |
| Agents | Five AgentCore runtimes from one ECR image | A2A protocol, port 9000. `AIDLC_CAPABILITY_CAPABILITY` selects the agent. Each has its own IAM role. |
| Tool access | AgentCore Gateway (existing CloudFormation template) | Wrapped by the stack but disabled until the three governed target functions exist. |
| Models | Bedrock Converse and Titan embeddings | Agents call a registered deployment chosen by model governance, never a model name from a request. |
| Operational state | DynamoDB (existing CloudFormation template) | Workspaces, tasks, plans, executions, artifact metadata, audit, traces. |
| Artifacts and payloads | S3, KMS-encrypted, versioned | Bucket names are resolved from Resource Binding aliases at run time. |
| Knowledge | Aurora PostgreSQL Serverless v2 with pgvector | Private subnets, TLS required, reachable only from the agents' security group. |
| Secrets | Secrets Manager under `<prefix>/<environment>/connections/<type>/<alias>` | Terraform creates containers; values never pass through Terraform or the repository. |
| Identity | OIDC; Cognito user pool for prototype staging | Authorization code with PKCE, public client, admin-created users only. |
| Observability | CloudWatch logs, metrics (EMF), alarms and dashboard; CloudTrail | Platform alarms come from the existing CloudFormation template. |

## Network paths

### Public (inbound from the internet)

| Path | Protection |
| --- | --- |
| Browser to CloudFront, `/*` | TLS 1.2+, HSTS, content security policy, optional WAF web ACL. Static content only. |
| Browser to CloudFront, `/invocations` and `/ping` | Forwarded to API Gateway, never cached. `/invocations` requires a valid token at API Gateway and again in the function. |
| Browser to the identity provider | Sign-in pages and token endpoint of the provider. |
| API Gateway default endpoint | Reachable directly as well as through CloudFront. This adds no access: the same token checks apply. See decision D-3. |
| AgentCore runtime endpoints | AWS-hosted HTTPS endpoints. AgentCore rejects any request without a token from the configured issuer and client; the agent validates the token again and authorizes the caller. |

Nothing else accepts traffic from the internet. The database, buckets, table and secrets have no public path.

### Private (inside AWS)

| From | To | How |
| --- | --- | --- |
| Lambda control plane | DynamoDB, S3, AgentCore control API, itself (asynchronous invoke) | AWS APIs with the function's role. The function is not in the VPC and has no database or secret access. |
| Lambda control plane | Agent runtimes | HTTPS A2A, forwarding the caller's bearer token. No service credential is used to act for a user. |
| Agents | DynamoDB, S3 | Gateway VPC endpoints. |
| Agents | ECR, CloudWatch Logs, Secrets Manager, Bedrock runtime | Interface VPC endpoints (private DNS); their security group allows 443 from agents only. |
| Agents | Knowledge database | TCP 5432, TLS verified against the RDS certificate authority, security-group reference from agents to database. |
| Operator | Knowledge database (schema, reader credential) | RDS Data API with the master secret's ARN. No bastion and no network path into the VPC. |

### Outbound (to the internet)

| From | To | Status |
| --- | --- | --- |
| Agents | Identity provider signing keys (JWKS) | Through the NAT gateway. Required for token validation when the provider is not reachable privately. |
| Agents | Git, Jira, ServiceNow | **Not connected.** The connectors do not exist in this repository yet. When they do, traffic leaves through the NAT gateway's single elastic IP, which the external systems can allow-list. |
| Lambda control plane | Identity provider signing keys | Lambda service network (the function is outside the VPC). |

The agents' security group allows outbound 443 and 5432 only. With `enable_nat_egress = false` there is no route to the internet at all, and agents reach only AWS services with endpoints in the VPC. Restricting outbound traffic to named hosts (rather than any host on 443) needs AWS Network Firewall or a filtering proxy and is decision D-2.

## Identity and trust between components

1. The browser signs in at the identity provider and holds an access token. It is the only credential the browser has.
2. API Gateway checks the token's issuer and client. The function checks signature, issuer, client, expiry and subject again, then authorizes the operation against memberships and roles from the seed.
3. The control plane calls an agent with the caller's token. AgentCore checks it; the agent checks it; the agent's trust resolver confirms the session is a known platform execution for that caller and initiative.
4. Tool calls are authorized at the tool boundary with the caller's permissions and tool policy. A model's output never decides authorization.
5. Workload IAM roles grant access to AWS resources only. They carry no user authority.

## Resource Bindings and physical routing

Initiative Profiles and Resource Bindings name logical resources and connection aliases. Physical details are resolved inside adapters:

| Logical name | Resolved by | Physical detail, never shown to agents or prompts |
| --- | --- | --- |
| Artifact bucket alias | `AIDLC_DEPLOY_ARTIFACT_BUCKETS` | Bucket name |
| Knowledge `connection_alias` | `ConnectionSecrets` and Secrets Manager | Host, port, database, username, password |
| Knowledge table and namespace | Resource Binding, validated as plain identifiers | Schema and table in the bound database |
| Model deployment ID | Model registry | Bedrock model or inference profile ID |

Agents see logical source names such as `architecture`. They cannot name a host, a table, a secret or a bucket.

## Lambda or ECS/Fargate

The control plane runs on Lambda because every request is short: reads and writes answer in milliseconds, and long agent work is handed to an asynchronous invocation of the same function (`task.resume` returns at once and the console polls `task.status`).

Move the control plane to ECS/Fargate when a measured need appears:

| Signal | Why Lambda stops fitting |
| --- | --- |
| A single plan regularly needs more than about 14 minutes of orchestration | The function limit is 15 minutes. The platform marks the cut-off step `uncertain`, which then needs an operator. |
| Server-sent events or WebSockets to the console are required | API Gateway HTTP API plus Lambda cannot hold a stream open. |
| Cold starts break the read objective (p95 800 ms) at observed traffic | Provisioned concurrency is the first fix; a service is the second. |
| Sustained concurrency makes per-request pricing exceed a small always-on service | Cost. |

The move does not change domain contracts. `ai_dlc.adapters.orchestrator.host:create_app` is the same application as an ASGI server, and `infrastructure/agentcore/orchestrator/Dockerfile` already packages it. Only the adapter in front and the Terraform compute resources change.

## When to add other services

| Service | Add when |
| --- | --- |
| SQS | Detached drives need buffering, ordering or a dead-letter queue beyond Lambda's asynchronous invoke; or ingestion and indexing jobs are built. |
| EventBridge | Other systems need lifecycle events (design approved, verification completed). |
| WAF | The console is exposed beyond a known user group, or policy requires it. The stack accepts a web ACL ARN. |
| Network Firewall | Outbound traffic must be limited to named hosts (decision D-2). |
| ECS/Fargate | See above. |

## What is not built yet

These are integration dependencies, tracked in [acceptance tracking](../operations/acceptance-tracking.md). Each fails closed today.

- Jira, ServiceNow and remote Git connectors and their AgentCore Gateway target functions.
- A Git source for agent workspaces. Implementation and code-analysis file reads answer `RUNTIME_CONFIGURATION`.
- A knowledge ingestion pipeline. The schema and the retrieval adapter exist; nothing writes chunks.
- Durable stores for administration, approvals and the governance ledger. Those console operations answer `*_not_configured`.
