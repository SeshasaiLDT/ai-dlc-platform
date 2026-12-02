# Reusable SDLC capability agents

Epic AIDLC-9. Five initiative-agnostic agents: **Investigation**, **Change Impact**, **Code
Analysis**, **Implementation** and **Verification**. A new initiative onboards through its
Initiative Profile, Resource Bindings and trusted capability settings. No agent source changes.

## Contract (AIDLC-67)

`src/ai_dlc/application/capability_agents/contracts.py` defines the payload inside the existing
harness envelopes. Requests are `Invocation.input`. Results are `ExecutionResult.output`.
Status, `ExecutionError`, request/correlation/trace identifiers, A2A transport and the registry
manifest are unchanged. The contract is versioned (`CONTRACT_VERSION`, currently `1.0.0`). A
request may carry any `1.x.y`; another major is rejected. Output always states the version the
agent implements.

| Common element | Shape |
| --- | --- |
| Input | `objective`, logical `references` (Jira issues, ServiceNow records, knowledge sources, repositories, artifacts), optional `limits` that can only tighten trusted limits |
| Evidence | `ev-N` ledger entries the **runtime** records from governed tool results: source type, logical source ID, locator, revision, SHA-256 of the observed content, bounded excerpt |
| Sources | per-source status: `consulted`, `empty`, `denied`, `unavailable`, `not_configured`, `skipped` |
| Uncertainty | statement, reason (`missing_context`, `source_unavailable`, `source_denied`, `conflicting`, `insufficient`), cited evidence |
| Status | `outcome`: `completed`, `partial` (needs `partial_reason`) or `insufficient_evidence`. Hard failures use `ExecutionResult.error` with a stable code from `ERROR_CODES` |
| Artifacts | the harness `ArtifactReference`; the platform publishes step output with verified lineage |
| Iterations | what the bounded loop spent and which limit, if any, was exhausted |
| Lineage | initiative, request, correlation, trace, session, task, agent ID/version and environment class, copied from the trusted `AgentContext` |

Rules enforced by the models themselves:

- Requests and outputs are `extra="forbid"`. A request cannot carry an initiative, principal,
  permission, endpoint, credential, path or environment claim.
- Logical identifiers only. URLs, slashes and traversal are not valid references. Focus paths
  must be repository-relative and traversal-free.
- Every evidence ID a payload cites must exist in the output's evidence ledger.
  Findings, supported impacts, affected files and risks must cite evidence.
- Change Impact states every impact dimension exactly once (assessed, or not assessed with a
  reason) and reports impacts only for assessed dimensions.
- A Verification `pass` verdict is only valid when every criterion is met with evidence, no high
  or critical finding exists, every check passed, the subject was unchanged, and the reviewer
  was independent. The verdict is `authority: "advisory"`; approval is a separate decision.

Manifests are built from the same models (`capability_manifest`) and registered through the
existing agent registry. The orchestrator finds a capability agent by capability name and holds no
catalog of agents.
