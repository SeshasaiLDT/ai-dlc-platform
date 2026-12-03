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

## Bounded iteration (AIDLC-74)

Every capability agent runs on one shared loop (`engine.py`): reason with the model, optionally
read one governed tool, observe, repeat, then give a final output. `LoopGovernor` (`limits.py`)
meters each loop in the real execution path:

| Loop | Limit (trusted config) | When exhausted |
| --- | --- | --- |
| Reasoning steps (model calls) | `max_reasoning_steps` (1-50) | partial result, or failure when nothing useful was gathered |
| Tool calls | `max_tool_calls` (0-100) | the extra call is **not** executed |
| Output repair (malformed JSON, forged citations, schema violations) | `max_repair_attempts` (0-3) | partial or failure |
| Review rounds (verification feedback to implementation) | `max_review_rounds` (0-10), capped by the Initiative Profile's `review.maximum_review_attempts` | `iteration_limit_exhausted` |
| Repeated identical call | `max_repeated_calls` (0-3) | the repeat is answered from the recorded result once, then the run stops |
| Deadline / cancellation | the trusted `AgentContext` | `timed_out` / `cancelled`, checked before every model call, tool call and repair |

### Runtime I/O around the loop is governed too

Preparation and conclusion perform real I/O (reading a design or subject artifact, the final workspace
diff, generator provenance, check records, the review record). `governed_io.py` (`GovernedIO`) puts
all of it behind the same admission as a model-requested tool call:

- **Tools** (for example `workspace_diff`) must be in the trusted `allowed_tools` list; a policy that
  excludes one means it is never requested. **Trusted ports** (artifact reader, record stores) are
  runtime-owned and not tools, but are metered, deadline-aware and finite like tools.
- **Budget.** Every such operation counts in `iterations.tool_calls`; the totals are read from the
  governor *after* conclusion. An agent declares what it must do (`reserved_io`: Implementation 2
  + artifact reads, Verification 6) and a run whose `max_tool_calls` cannot cover it is refused with
  `tool_budget_insufficient` **before** any write; the model loop is held back from that reserved
  share, so mandatory evidence collection can never be starved or silently exceeded.
- **Deadline and cancellation** are checked before starting and while waiting (through the resilient
  executor). Each wait is finite (`io_timeout_seconds`, default 30s). `asyncio` cancellation
  propagates. Limit: work already running in a worker thread or an external service cannot be forced
  to stop — the await is abandoned and that operation may still finish.
- **No false completion.** If the final diff cannot be read (not allowed, budget, timeout, failure),
  Implementation returns `outcome: partial`, `workspace_state: unverified`, no claimed changes.
- A successful `workspace_apply_patch` / `workspace_commit` clears duplicate-call memory, so a build
  or test can be re-run on the new content instead of being answered from a stale earlier result.

Limits come from trusted per-initiative settings (`settings.py`). A request may carry `limits`
but can only **lower** them: a larger value is rejected with `limit_override_rejected`, never
clamped silently. Every limit has a hard ceiling that configuration itself cannot exceed.

Outcomes when a limit is reached:

- evidence was gathered: `SUCCEEDED` with `outcome: "partial"`, a `partial_reason`, the evidence
  ledger, source statuses and `iterations.exhausted`; unfinished sections are empty, never invented;
- nothing was gathered: `FAILED` with `iteration_limit_exhausted` and the limit that stopped it;
- deadline or cancellation: `TIMED_OUT` / `CANCELLED`; the partial evidence is preserved in
  `error.details` because those statuses cannot carry an output.

Self-referential and recursive loops are prevented structurally. Capability agents have no
delegation port, so they cannot call themselves or each other; a request cannot name an agent
(unknown fields are rejected); the only way to continue a run is the metered loop, which is finite
by construction; and a repeated request ends the run early rather than burning every step. The
loop does not expand an orchestration plan or implement its own recovery: durable retries stay
with the existing recovery service.

### Evidence is runtime-owned

The model never authors the evidence ledger, source statuses, iteration counts, lineage or
outcome. A tool result becomes an `ev-N` ledger entry with a SHA-256 of the observed content. A
final answer citing an ID that was not observed is rejected and repaired within the repair limit.
Denied, unavailable and unconfigured sources are reported as such and surfaced as uncertainties.
Telemetry carries event names and counts only. Prompts, tool arguments and tool output stay out.

### Production versus non-production

`environment_class` is deployment configuration. Production defaults to no source excerpts in the
result (`excerpts: none`) and the prompt tells the model the systems are live; non-production keeps
bounded excerpts. Neither is a request field and neither is POS logic.

## Investigation agent (AIDLC-68)

`InvestigationAgent` investigates an incident or question and reports **findings**, the **evidence**
behind each, **uncertainties** and **recommended next actions**.

- **Environment is configuration.** `InitiativeCapabilitySettings.environment_class` is
  `production` or `non_production`. Production withholds source excerpts from results (the SHA-256
  still lets a reviewer confirm content) and tells the model the systems are live. A request
  cannot set or change it.
- **Tools.** Jira and ServiceNow reads, remote Git reads and `knowledge_search`, each through the
  harness `ToolProvider` port: `GatewayToolProvider` for enterprise tools and
  `KnowledgeToolProvider` (`application/knowledge/harness.py`) for knowledge. Discovery,
  authorization, tool policy, approvals and Resource Bindings are enforced there, never in the agent.
  The agent cannot see or request write tools.
- **Honest sources.** A source that was denied by policy, not offered to the user, out of scope,
  unconfigured, unavailable or empty is reported in `sources` and `uncertainties`. Nothing is
  guessed. A request that references something outside the user's authorized scope is reported
  `denied` without any tool call.
- **No initiative-specific logic.** A test fails if workflow-specific vocabulary appears in the
  package. A second initiative uses the same agent through its own profile and settings.

## Change Impact agent (AIDLC-69)

`ChangeImpactAgent` assesses what a proposed change touches across business process, application,
API, data, upstream, downstream, operational and documentation impact.

- **Initiative architecture context.** It reads the initiative's own design and architecture
  knowledge sources (`knowledge_search`, filtered to the trusted initiative), issue history and
  repository metadata. The prompt lists the logical sources the user is authorized to name.
- **Every dimension is accounted for.** `coverage` must state each dimension exactly once, as
  `assessed` or `not_assessed` with a reason, and an impact may only be reported for an assessed
  dimension. A change that "as available" covers three dimensions says so about the other five.
- **Supported versus unknown.** Each impact is `supported` (cited evidence shows it), `inferred`
  (reasoned from cited evidence) or `unknown` (no basis). Supported and inferred impacts must cite
  ledger evidence; unknowns carry none. `missing_context` lists what would change the answer.
- **Attribution.** Sources and evidence keep their logical source ID, locator and content digest.
  Denied and unavailable sources become uncertainties.
- **Upstream input.** An earlier Investigation output may be passed as context. It is validated as
  an `InvestigationOutput`, shown to the model as unverified, and never copied into this agent's
  evidence ledger.
- **Partial results** (a limit was reached) mark every dimension `not_assessed` and keep the
  evidence already gathered.

## Code Analysis agent (AIDLC-70)

`CodeAnalysisAgent` is read-only: it inspects affected repositories, modules, files, dependencies,
tests, complexity and risks in a real isolated task workspace.

- **Workspace.** It uses the governed local workspace (`LocalWorkspaceToolProvider`, a harness
  `ToolProvider` over `GovernedWorkspaceService`). Two new read-only operations, `list_files` and
  `read_file`, were added (policy operations `LOCAL_LIST_FILES` and `LOCAL_READ_FILE`, READ risk).
  They list tracked files and read bounded (16 KiB) text from a contained path. Traversal,
  absolute paths, `.git`, symlinks and binary files are refused, and no host path is returned.
- **Read-only by construction.** Patch, build, test, checkout, commit and cleanup tools are never
  offered to this agent. A test confirms the workspace and source repository stay unchanged.
- **Grounded claims.** An affected file must appear in evidence the agent cited, and its repository
  must be authorized, otherwise the draft is sent back for repair.
- **Language and build metadata** come from the initiative profile (build profiles), not from the
  model or the request. A different language needs only different configuration.
- **Isolation.** Workspaces are keyed by initiative, workspace and task; another task cannot read them.

## Implementation agent (AIDLC-71)

`ImplementationAgent` changes code **only in an isolated local task workspace**. It never pushes.

- **Governed writes.** `workspace_apply_patch`, `workspace_build` and `workspace_test` run through the
  same `GovernedWorkspaceService` as every other workspace tool: authorization, exact tool policy,
  approval gates, Resource Binding resolution and audit. Writes use the idempotent write path and are
  never replayed automatically. No remote write, push or pull-request tool is in the agent's catalog;
  `workspace_commit` (local commit) is offered only when the request asks for it and policy allows.
- **Runtime-owned facts.** After the loop the runtime reads the diff back with `workspace_diff`
  (SHA-256, size, changed files, untracked files, truncation) through the governed path above and
  reports each build/test result from the tool output.
- **Checks are bound to content.** The workspace executor computes a bounded, path-free
  `content_identity` (SHA-256 over HEAD, the index, the working-tree diff and every untracked file;
  ignored files excluded; anything it cannot cover completely fails closed). Each build/test reports
  the identity before and after it ran, plus its build profile. A `ValidationRun` carries its
  repository, profile, identity and `applies_to_final`, true only when it was recorded, did not
  itself change the content (`mutated_content`), used the expected profile and ran on exactly the
  final content. Earlier runs stay as history with `applies_to_final: false`; after patch B only a
  rerun validates B. Without a configured `CheckRecordStore` (or if it fails) results are reported
  with `verified: false` and an uncertainty.
  Files the model describes but the diff does not show are dropped and reported as an uncertainty. A
  completed result with nothing applied is downgraded to `insufficient_evidence`.
- **Write status.** `applied_local`, `denied`, `approval_required` (the write was refused while the
  initiative's `git_write.human_approval_required` is set) or `not_attempted`. The workspace service
  reports an unsatisfied approval gate as a permission denial, so `approval_required` is inferred
  from trusted initiative policy; the agent does not request or grant approvals itself.
- **Approved design.** With `CapabilityPolicy.require_approved_design` the run refuses to start
  (`design_approval_required`, `design_unavailable`, `design_not_approved`) unless the design artifact
  exists, its body matches the recorded digest and an approval bound to that digest exists. The design
  becomes seeded `artifact` evidence for the model.
- **Revision rounds** are derived from artifact lineage (number of earlier `implementation_result`
  ancestors), never from the request, and are bounded by the initiative's
  `review.maximum_review_attempts`; beyond it the run ends `review_rounds_exhausted`.
- **Artifact access** goes through `ArtifactReader` (`ArtifactServiceReader` wraps `ArtifactService`
  for the trusted principal); the agent never sees a store or path.

## Verification agent (AIDLC-72)

`VerificationAgent` reviews one immutable subject artifact against acceptance criteria and optional
security and architecture rules. Its result is **advisory** (`authority: "advisory"`); it never
approves, merges or deploys.

- **Independence comes from the model path, not a flag.** The agent runs on the
  `independent_reviewer` role through `GovernedModelProvider` (an adapter over the existing
  `GovernedModelClient`: registry routing, budget and quota admission, accounting, fallback). The
  review requirements come from the initiative review policy (`ReviewRequirements`). Generator
  provenance comes from a trusted `GeneratorProvenanceSource`. If the generator is unknown and the
  policy does not allow that, or no eligible independent deployment exists, the run fails closed with
  `independence_unverifiable` and no model is called. The generator is never used to review itself. The
  output reports the reviewer deployment, model, provider and any independence violations from the
  trusted registry record of the deployment that actually answered.
- **Read-only.** The context is attenuated with `attenuate_for_review` (no write or admin
  permissions) and only read tools are offered. This removes write permission from platform
  components that check the context; production must still use read-only credentials upstream.
- **Subject integrity.** The subject is read at the start (body must hash to the recorded digest) and
  again at the end. If it changed, `unchanged_during_review` is false and the verdict cannot be `pass`.
- **Runtime-computed verdict.** `fail` when any criterion is `not_met`, a high/critical finding exists
  or a recorded check failed. `pass` only when every criterion is `met` with cited evidence, no blocking
  finding, all checks passed, the subject is unchanged and the reviewer is independent. Otherwise
  `inconclusive`. A model that states a verdict has its output rejected. Criteria the review did
  not address are `not_evaluable`.
- **Checks come only from trusted platform records.** The body of an `implementation_result` is what
  an implementation *reported*; a digest-valid artifact, or even a verified producer, shows who made
  it, not that anything ran. A reported run counts only when (1) the artifact was published as the
  output of a succeeded `implementation` step (verified producer, capability and execution lineage,
  from `publish_step_output`, never from a user upload or `reported_agent_id`), (2) a `CheckRecord`
  the runtime wrote (`checks.py`) exists for the same initiative, execution, repository, profile and
  kind, (3) its recorded outcome agrees with the reported status and exit code, (4) the command did
  not mutate content, and (5) the record's `content_after` equals the content identity the artifact
  reports as final. Anything else is reported as `not_run` ("unverified: ...") and prevents a pass;
  contradictory or malformed records never pass, a store failure yields `inconclusive`, and a failed
  trusted check still yields `fail`. The verdict stays advisory and is not an approval.
- **Optional recording.** `ReviewServiceRecorder` records the outcome through the existing
  `IndependentReviewService`, which re-validates provenance, independence, evidence and attempt
  limits. The deployment supplies the trusted evidence records; a rejected record leaves
  `review_record_id` empty.

## Trusted check records

`CheckRecord` (`schema_version 1.0.0`, strict, write-once, initiative-scoped) holds initiative,
execution, task, repository, build profile, kind, exit code, success (must equal `exit_code == 0`),
and the content identity before/after. `record_id` is deterministic over those fields, so recording
the same observation twice is one record and a different record under the same id is a conflict.
Records are written only by `ImplementationAgent` from the governed workspace's own result, under
the execution identity resolved at the receiving boundary. They are not artifacts, so no caller can
upload one. `InMemoryCheckRecordStore` is process-local (tests and local runs only);
`DynamoDbCheckRecordStore` stores them in the existing single operational table
(`INIT#<id>#CHECK#<record_id>`, conditional put). Existing immutable artifacts and accepted plans are
unaffected: an older `implementation_result` without record ids is simply unverified (`inconclusive`),
and the evaluation dataset moved to 1.1.0 to add the fabricated-upload case.

## Hosting and composition

One process hosts one capability. `ai_dlc.composition.capability_agents` assembles it; the ASGI
receiving boundary is `adapters/capability_agents/host.py` (`GET /ping`, `POST /a2a` JSON-RPC
`SendMessage`/`CancelTask`, terminal responses only: no streaming or push, like the harness adapter).

Request path: bearer credential -> `AuthenticationService` (receiving boundary) -> principal in the
SDK server call-context state only -> `CapabilityTrustResolver.preflight` rejects (401/403/400)
**before** any task starts -> `A2AServerAdapter` -> `CapabilityAgent.execute` with a per-invocation
`Bound` (governed gateway, knowledge, local workspace, `GovernedModelProvider`, artifact reader,
check records). The claimed initiative is only a *selection* validated against membership and role
capability; the execution must be one the platform knows; serialized permissions/roles/principals in
metadata or input are ignored (`tests/test_capability_hosting.py`). A caller deadline can only shorten
`max_invocation_seconds`. Reviewer independence and the review ceiling come from the Initiative
Profile review policy, not the request.

### Task ownership and cancellation

The SDK scopes stored tasks by ``ServerCallContext.user.user_name``. The host sets that user to
``PrincipalUser``, whose name is a JSON array ``[provider, subject_id]`` of the *authenticated*
principal, so the same subject asserted by two identity providers is two owners and no delimiter in
either part can forge another. ``OwnedTaskStore`` wraps whichever ``TaskStore`` the operator injects
(use a shared one in production) and stamps each task with its owner and initiative in the task's own
metadata, so ownership survives service instances. A read, write or delete by anyone else behaves as
if the task did not exist.

`CancelTask` is authenticated like `SendMessage`, then: the task is loaded **by the caller's owner
scope** (the id in the payload is only a lookup key); the initiative comes from the persisted stamp,
not the payload; current membership and capability are re-checked; only then does the SDK handler
run. A missing task, another owner's task, a different identity provider, an ended membership and a
task in an initiative the caller is not in all answer the same 404 `task_not_found`, and none of them
changes state or signals the running work. An already finished or cancelled task answers 409
`task_not_cancelable` and is unchanged. `HostedA2AExecutor` makes cancellation possible: it persists
the task as `working` before any work starts (the shared adapter only reports a terminal task, which
leaves nothing to cancel) and delivers the result as artifact and status updates; the cancellation
`RequestContext` has no `SendMessage` envelope, so the trusted context is rebuilt from the persisted
task and the already-verified initiative. Authorized cancellation of local work raises
`asyncio.CancelledError` in the running invocation. Through a different host instance sharing task
storage it updates the stored task, but that instance holds no handle on work running elsewhere, so
**requesting cancellation is not proof that the other instance stopped or that external side effects
stopped.**

Run it:

```bash
export AIDLC_CAPABILITY_CAPABILITY=verification          # one of the five capabilities
export AIDLC_CAPABILITY_PUBLIC_URL=https://agents.example.org/verification/a2a
export AIDLC_CAPABILITY_RESOURCE_ENVIRONMENT=runtime     # the environment your bindings use
export AIDLC_CAPABILITY_DEPENDENCIES=my_company.wiring:build_dependencies
pip install '.[runtime]' && python -m ai_dlc.composition.capability_agents
```

Configuration is strict: every `AIDLC_CAPABILITY_*` variable must be known (`BIND_HOST`,
`BIND_PORT`, `AGENT_VERSION`, `MAX_INVOCATION_SECONDS`, `IO_TIMEOUT_SECONDS`, `MAX_CONTEXT_TOKENS`,
`RESERVED_OUTPUT_TOKENS`, `REQUIRE_KNOWN_EXECUTION`), invalid values exit with code 2, and values are
never echoed. `host.register(registry)` publishes the manifest (`catalog.capability_manifest`) through
the existing registry; the orchestrator discovers it by capability with no orchestrator change, and
the Agent Card is built exactly as the orchestrator builds it from that manifest.

**What the operator must supply** (`CapabilityHostDependencies`; this repo creates none of it, and no
team, repository or resource name is hardcoded):

| Dependency | Needed by |
| --- | --- |
| `AuthenticationService` over the real identity provider validation (JWT/OIDC) | all |
| `GatewayContextResolver` (initiative registry, memberships, role policy granting the capability) | all |
| Per-initiative capability settings (`CapabilitySettingsProvider`) | all |
| Governed enterprise gateway runtime (policy, Resource Bindings, Jira/Git/ServiceNow connectors and credentials) | all |
| `GovernedModelClient` + model registry reader, with the real model provider/credentials and shared governance ledger | all |
| Shared durable idempotency store for the resilient executor | all |
| Knowledge service over the real vector store | read capabilities |
| `ExecutionDirectory` (`WorkspaceExecutionDirectory` over the workspace repository) | when `REQUIRE_KNOWN_EXECUTION` (default) |
| Local workspace handler (policy, bindings, git mirror source, writable temp space; plus build tooling for Implementation) | Implementation, Code Analysis |
| Durable `CheckRecordStore` (`DynamoDbCheckRecordStore` over the operational table) | Implementation, Verification |
| `ArtifactService` (DynamoDB metadata, S3 bodies) | Implementation (designs), Verification |
| `GeneratorProvenanceSource` (trusted record of which deployment generated the subject) | Verification |
| `ReviewRecorder` (`ReviewServiceRecorder` over a durable review store; none exists in this repo) | optional |
| `ApprovalLookup` for human write approvals (default: none, so gated writes report `approval_required`) | optional |
| `TelemetryProvider` (for example `Fanout(MetricsTelemetry, TracingTelemetry)` with durable sinks) | recommended |
| A2A `TaskStore` shared by every instance (default in-memory, which is not shared; ownership stamps live in the stored task) | multi-instance |
| TLS termination, ingress, worker/compute, networking, IAM, secrets, scaling | all |

## Evaluation datasets (AIDLC-73)

`src/ai_dlc/evaluation/` holds a versioned dataset (`datasets/manifest.json`, `dataset_version`) and
a runner. Run it from a repository checkout:

```bash
PYTHONPATH=src python -m ai_dlc.evaluation                       # all cases
PYTHONPATH=src python -m ai_dlc.evaluation --capability verification
PYTHONPATH=src python -m ai_dlc.evaluation --agent-version 1.1.0 --repeat 3 \
    --output report.json --baseline previous-report.json         # compare versions, gate regressions
```

- **Coverage.** 21 cases across Investigation, Change Impact, Code Analysis, Implementation and
  Verification, each capability with at least one **POS** and one **non-POS** scenario. POS wording
  lives only in dataset files, never in agent code. Non-POS cases run on other initiatives and
  languages through configuration alone.
- **Rubrics.** Every case carries a `rubric` (machine-checked: status, error code, field equality,
  minimum item counts, evidence source types, per-source status, no excerpts, forbidden text) and
  `rubric_notes` (the human description of the expected outcome).
- **Repeatable across versions.** `--agent-version` labels a report, `--repeat` checks that repeated
  runs agree, and `--baseline` reports regressions against an earlier report (non-zero exit).
- **What this is not.** Model replies and tool results are scripted per case, so this is an offline
  **contract and regression evaluation** of the agents' handling (validation, evidence, honest
  sources, limits, verdicts, independence). It says nothing about live model quality, and it uses
  the checked-out code under the label you give it.

## End-to-end validation (AIDLC-75)

`tests/test_capability_agents_e2e.py` runs the agents through the real orchestrator, agent registry,
planning, durable recovery and A2A server/client wire adapters (only the SDK transport is a double),
using manifests from `capability_manifest`:

| Concern | Covered by |
|---|---|
| Initiative context | trusted `AgentContext` built by the platform; lineage carries the initiative; request claims are rejected |
| Permissions | the orchestrator refuses a capability the principal lacks before any agent or model runs; reviewer context is attenuated |
| Tools | the harness `McpClient` facade over provider doubles (the real gateway, knowledge and workspace providers are covered by their own agent tests) |
| Model routing | `GovernedModelProvider` over `GovernedModelClient`: role routing, registry, admission, accounting; reviewer independence |
| Artifacts | a published implementation result is read through the real `ArtifactService` and verified |
| Telemetry | real `TracingTelemetry` and `MetricsTelemetry` receive event names and counts, never content |
| Registry discovery | a capability with no registered agent fails `agent_not_found`; registering a manifest makes it dispatchable with no orchestrator change |
| Non-POS scenarios | the same agent classes run on other initiatives and languages through configuration alone (`configs/capability-agents/`) |

Running locally:

```bash
source .venv/bin/activate
pytest -q                                              # whole suite (offline)
pytest tests/test_capability_agents_e2e.py -q          # end-to-end
PYTHONPATH=src python -m ai_dlc.evaluation             # offline evaluation dataset
```

## Coverage of AIDLC-9 acceptance criteria

| Ticket | Where |
|---|---|
| AIDLC-67 contract | `capability_agents/contracts.py`, `catalog.py`, `tests/test_capability_contracts.py` |
| AIDLC-74 bounded iteration | `limits.py`, `settings.py`, `engine.py`, `tests/test_capability_limits.py` |
| AIDLC-68 Investigation | `investigation.py`, `knowledge/harness.py`, `tests/test_investigation_agent.py` |
| AIDLC-69 Change Impact | `change_impact.py`, `tests/test_change_impact_agent.py` |
| AIDLC-70 Code Analysis | `code_analysis.py`, `local_workspace/harness.py`, `tests/test_code_analysis_agent.py` |
| AIDLC-71 Implementation | `implementation.py`, `artifacts.py`, `governed_io.py`, `tests/test_implementation_agent.py`, `tests/test_capability_conclusion_io.py`, `tests/test_capability_check_binding.py` |
| AIDLC-72 Verification | `verification.py`, `checks.py`, `model_governance/harness.py`, `review_recording.py`, `tests/test_verification_agent.py`, `tests/test_check_records.py` |
| Hosting / composition | `composition/capability_agents.py`, `adapters/capability_agents/`, `tests/test_capability_hosting.py` |
| AIDLC-73 evaluation | `src/ai_dlc/evaluation/`, `tests/test_capability_evaluation.py` |
| AIDLC-75 end-to-end | `tests/test_capability_agents_e2e.py` |

## Limitations

* A runnable hosting entry point and composition ship (see Hosting and composition), but **no
  deployment infrastructure** (compute, ingress, IAM, secrets, AgentCore provisioning) and no
  production wiring of the real AWS/model/connector clients; operators supply those. No live AWS or
  model call was made by any test.
* The local workspace is keyed by the A2A task id the SDK assigns, so it lasts for one invocation; a
  retried or later invocation gets a fresh workspace. Continuing a change across invocations needs a
  deployment-supplied workspace handler that maps the platform task to a durable workspace.
* Platform audit for hosted runs comes from the governed services (tool policy, workspace, model
  governance, artifacts) and telemetry; the host adds no separate audit trail of its own.
* Generator provenance for Verification is not derivable from step-output artifacts (the model is
  "unavailable" there), so the operator's `GeneratorProvenanceSource` is required for independence.
* A check record proves the platform ran a command on specific content under an execution; it does
  not prove the command is a good test. Content identity covers HEAD, index, working tree and
  untracked files up to bounds (2000 untracked files, 4 MiB each, 8 MiB diff); beyond them identity
  fails closed and results stay unverified. Ignored files are not part of the identity.
* Hosted Code Analysis gets the real governed local workspace but only through
  `ReadOnlyToolProvider`: prepare, list, read, status and diff are discoverable and callable; patch,
  build, test, checkout, commit and cleanup are neither, whatever the model or agent list asks for.
  Authorization, repository scopes, bindings and tool policy stay in the inner provider. It needs
  `workspace_handler` at startup.
* Task listing, streaming and push are not exposed by the host; cancellation across instances only
  updates shared state (see Task ownership and cancellation).
* `GovernedIO` cannot force-stop work already running in a thread or external service (see above).
* Offline model and tool doubles prove contract handling, not live model quality or live provider behaviour.
* The end-to-end tests do not wire the real enterprise gateway into the orchestrated flow. Gateway and
  knowledge tool paths are exercised in the Investigation, Change Impact and Code Analysis tests.
* `ArtifactServiceReader` and artifact publication are exercised against in-process DynamoDB/S3 doubles.
  `publish_step_output` is covered by the existing artifact tests, not re-run through these agents.
* Read-only reviewer and analysis behaviour removes write permission inside the platform; external
  systems still need read-only credentials. Local workspaces are temporary and are not durable storage.
* In-memory repositories used in tests are not durable production storage.
* An approval-gated local write is reported as `approval_required` (inferred from initiative
  policy because the workspace service reports an unsatisfied gate as a permission denial).
