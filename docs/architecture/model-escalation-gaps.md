# Remaining gaps: Haiku-first escalation and conversational orchestration

Status: analysis only. Nothing in this document is implemented by the Connections and
Configuration work; it records what that work found, with the existing interface each gap
should be closed through. Paths are relative to `src/ai_dlc/` unless they start with `docs/`.

The Model Configuration screen registers deployments per role (`routing`, `standard_reasoning`,
`deep_reasoning`, `independent_reviewer`) and edits the profile's `reasoning`, `review` and
`inference_controls` sections. Those settings are stored and validated today. The gaps below are
about which of them a deployed runtime actually acts on.

## What works today

- **Governed model path.** Registry lookup, admission (budget, quota, unknown cost fails closed,
  per-request cap), Bedrock Converse, usage commit and same-role fallback
  (`application/model_governance/client.py`, `service.py`, `fallback.py`,
  `adapters/model_governance/bedrock.py`).
- **Registry eligibility.** Role, capability, context, classification, provider, region, pricing
  and latency, failing closed, from one snapshot (`application/model_registry/eligibility.py`).
- **Reviewer independence at selection time**, from registry metadata including `model_family`
  and provider (`application/review/independence.py`, `model_governance/fallback.py`).
- **The reasoning tier policy as a pure function**: thresholds, fail-closed failure handling,
  escalation limit, no downgrade, serializable decision (`application/reasoning/`). Tested, not
  integrated.
- **`ClassifierFallback`** on the `routing` role, gated by the deterministic decision. Tested, not
  deployed.
- **Durable building blocks for conversations**: sessions, ordered session events, tasks, plan
  acceptance, durable execution, resume and cancel, approvals linked to tasks, traces, metrics.

## A. Haiku-first escalation

| # | Gap | What exists | What is missing | Close it through | Severity |
|---|---|---|---|---|---|
| A1 | The tier policy is never called at runtime | `reasoning/policy.py` `ReasoningTierPolicy.evaluate`; tests only | No caller in `deployment/agents.py`, `composition/capability_agents.py`, `capability_agents/base.py` or `engine.py`. The role is static: `policy.model_role or contract.model_role` (`capability_agents/base.py`) | `EngineSpec.role`, `CapabilityPolicy.model_role`, the agent `prepare()` hook, `GovernedModelProvider.invoke_model(role, ...)` | Blocks Haiku-first |
| A2 | The tier model has no routing tier | `TIERS = (STANDARD_REASONING, DEEP_REASONING)` (`reasoning/models.py`); `_decide` handles only none/standard/deep | `ROUTING` as a starting tier and a routing to standard step; `DecisionKind`/`TriggerCode` values for it; `ReasoningPolicy` fields for a starting tier and routing to standard thresholds. `max_escalations_per_task` allows 3 but the structure allows one step | `InitiativeProfile.reasoning` (`domain/initiative/models.py`), `ReasoningSignals`, `ReasoningDecision` | Blocks Haiku-first |
| A3 | Nothing produces trusted `ReasoningSignals` | Candidate sources: the token estimate in `model_governance/harness.py`, `agent_harness/context_budget.py`, loop governor counters and repair exhaustion in `engine.py`, `classify_failure` | No code computes `complexity_score`, `affected_components`, `repositories`, `dependency_relationships`, or maps repair exhaustion to `INSUFFICIENT_REASONING` | `ReasoningSignals`, `LoopGovernor`, `FinalCheck.problems` | Blocks Haiku-first |
| A4 | Escalation history is not durable | `ReasoningDecision.to_dict/from_dict`; durable execution records | No reasoning field on `TaskRecord`, `ExecutionRecord`, `DurableStep`, `Attempt`, `StepResult`; workflow recovery retries the same step on the same role | `ExecutionRecord`/`DurableStep` and the recovery repository; `Invocation.metadata` | Blocks escalation across attempts (not within one run) |
| A5 | Role requirement profiles are fixed | `RoleProfiles.defaults()` hard-coded in `deployment/agents.py` | The routing profile needs structured output, a declared `typical_latency_ms` (else `LATENCY_UNKNOWN`) and 4,096 output tokens because `GovernedModelProvider` always asks for that. `ModelRoleDefaults` in the profile is read nowhere; the seed has no role-profile section | `RoleProfiles.model_validate`, `DeploymentSeed`, `ModelRoleDefaults` | Blocks Haiku-first unless a Haiku deployment is registered to fit the defaults |
| A6 | The budget ledger is in memory | `GovernanceLedger` port; `InMemoryGovernanceLedger` | No durable adapter, so budgets and quotas hold within one runtime session only | `GovernanceLedger` | Hardening (required for real cost control) |
| A7 | Governance telemetry, approvals and classification are not passed in | Constructor parameters on `ModelGovernanceService` and `GovernedModelClient` | No telemetry (so `model.*` metrics are never emitted), no approvals (`require_approval` can never be satisfied), provider built without `data_classification` | Those constructor parameters | Hardening |
| A8 | Model call details are dropped before the console | `GovernedResult` carries attempts, usage, admission | Capability results, `StepResult` and `task.status` carry no role, deployment or cost | `ExecutionResult.metadata`, `TaskView.execution` | Hardening (needed to show escalation) |
| A9 | No model-call traces; reasoning and fallback metrics dropped | `TracedModelProvider` (tests only) | No `model.invoke` span in a composed path; `reasoning.*` and `model.fallback.*` are not in the metric catalog | `TracedModelProvider`, the span attribute allowlist, the metric `CATALOG` | Hardening |
| A10 | Usage and escalation are not audited | Usage records in the in-memory ledger; policy telemetry | No audit-trail write for admission, fallback, escalation or route classification | `build_operational_state(...).audit` | Hardening |
| A11 | `model_family` is not used in selection | Used for reviewer independence only | Not in eligibility or ranking | `FallbackPolicy.priorities`/`ordering` and `eligible_roles` already allow a per-role choice | Hardening |
| A12 | The classifier is not wired in the control plane | `ClassifierFallback`; `build_console_services(classifier=...)` | `control_plane.py` passes only the deterministic router; the control-plane Lambda builds no Bedrock client. `ClassifierFallback` takes one provider at construction while `GovernedModelProvider` is per invocation | `ModelProvider` port; `GovernedModelClient.invoke(..., profile=, initiative_revision=)` | Blocks routing free text; also the only use of the Haiku-class role |
| A13 | Generator provenance is never recorded | `GeneratorProvenanceSource` port; `GovernedModelProvider.last` | `NoRecordedProvenance` in `deployment/agents.py`, so Verification fails closed with `independence_unverifiable` under the default review policy; `review_recorder` not supplied | `GeneratorProvenanceSource`, `ReviewRecorder`, `ModelProvenance.from_registry` | Blocks Verification in AWS under default policy |

In short: today work starts on the role its capability is configured for and stays there.
"Haiku-first" needs A2 (a routing tier in the policy and profile), A3 (signals), A1 (a caller) and,
for escalation across attempts, A4.

## B. Conversational orchestration

The UI's `docs/conversation-backend-contracts.md` lists what the conversation experience still
drives from the browser. Each claim was checked against this repository and is accurate.

| # | Gap | What is missing | Close it through | Severity |
|---|---|---|---|---|
| B1 | No conversation turn operation | One idempotent server call that records the message, routes, and creates, plans and starts the task. `CreateTask` has no idempotency key | `RouteService.resolve`, `WorkspaceService.create_task`/`append_event`, `TaskExecutionService.submit_plan`/`start` (already idempotent) | Blocks |
| B2 | No server-side clarify/route/plan decision or multi-turn context | `RouteRequest` has no `session_id`; routing never reads session events; the classifier's `CLARIFICATION_REQUIRED`, alternatives and confidence collapse to `"unresolved"` | `RouteService`, `ClassificationResult`, `ListSessionEvents` | Blocks |
| B3 | Assistant events are written by clients | The server never appends an event; `task_created` is declared but never written; `SessionEvent` has no structured payload | `WorkspaceRepository.append_event` | Blocks |
| B4 | No initiative-wide conversation index or rename | `session.list`/`task.list` are per workspace; no `session.rename` | Workspace service | Hardening |
| B5 | No progress feed or streaming | No `task.events`; `task.resume` is detached and the client polls; Bedrock uses `converse`, the agent host does not stream | The trace store and `ExecutionRecord` revisions | Blocks streaming only |
| B6 | No retry of a finished task, no read of the accepted plan | `task.retry`, `task.get_plan` | Task execution service | Hardening |
| B7 | Routing limits | `known_inputs` is `dict[str, str]`; single step; no planner from free text to a multi-step plan | Planning service | Multi-step planning blocks |
| B8 | Citations, artifact rejection, approval summary | No span citations in capability contracts; no `artifact.reject` or `approval.summary` | Capability contracts, artifact service | Hardening |

## Not determined

- Whether each AgentCore session is a fresh process. It decides how far in-memory budget
  enforcement actually reaches.
- How a real seed assigns `eligible_roles`; only `configs/deployments/staging.example.yaml` is in
  the repository, and it gives one deployment the routing, standard and deep roles.
