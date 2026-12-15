# Test Pyramid and Quality Gates

Status: Implemented in GitHub Actions (AIDLC-87). Branch protection is not configured on either repository, so today the gates block promotion through the deployment workflow, not merging. Requiring the `gate` check on `develop` is a repository setting for the owner (open item O-2 in [acceptance tracking](../operations/acceptance-tracking.md)).

## Layers

| Layer | What it covers | Where | Runs in |
| --- | --- | --- | --- |
| Unit | Domain models, services, adapters in isolation | `tests/test_*.py` | Python checks |
| Contract | Cross-integration contracts: tool and gateway contracts, bindings, storage, A2A, deployment composition, infrastructure against code | `tests/contracts/`, `-m contract`, `test_deployment_*.py` | Quality gates: contract |
| Integration | The composed platform over local doubles, including hosted agents over A2A | `test_fullstack_world.py`, `test_deployment_composition.py`, `test_capability_agents_e2e.py` | Quality gates: contract |
| Security | Authorization, isolation, approval replay, secrets, prompt injection, audit fail-closed; dependency audit | `tests/security/` | Quality gates: security |
| Evaluation | Capability datasets, repeated for stability | `python -m ai_dlc.evaluation` | Quality gates: evaluation |
| Knowledge store | BM25, its statistics and triggers, the read-only role, and hybrid retrieval through the deployed composition, on PostgreSQL with pgvector (Bedrock is a double). A skipped test fails the job | `tests/test_hybrid_retrieval_postgres.py`, `infrastructure/database/` | Quality gates: knowledge-store |
| Load and resilience | SLO budgets over local doubles | `tests/performance/` | Quality gates: performance |
| SDK | The agent-harness package builds and its contracts hold | `sdk/agent-harness`, `test_sdk_package.py`, `test_agent_harness_contracts.py`, `test_capability_contracts.py` | Quality gates: sdk |
| Infrastructure | Terraform format and validate, generated CloudFormation drift, seed, deploy script | `infrastructure/`, `scripts/deploy/` | Quality gates: infrastructure |
| Packaging | Both images build for arm64 and start on their hosting contracts | `infrastructure/images/`, `scripts/ci/image-smoke.sh` | Quality gates: images |
| Browser, component | Console unit and browser tests with demo data | `ai-dlc-ui`: `npm run check`, `npm run test:e2e` | UI CI |
| Browser, cross-repository | The console against this platform at a pinned revision | `ai-dlc-ui`: `npm run test:fullstack` | UI CI: fullstack |

## Workflows

| Workflow | Trigger | Purpose |
| --- | --- | --- |
| `Python checks` (existing, unchanged) | Pull requests; pushes to `develop` | Lint, format, the full suite |
| `Quality gates` | Pull requests; pushes to `develop` | The gates above, and a final `gate` job that passes only if every one passed |
| `Deploy staging` | Manual | Plan or apply a build to staging |

## How a failed gate blocks promotion

1. `gate` needs every gate job and fails if any failed, was cancelled or was skipped.
2. `Deploy staging` checks, before anything else, that the requested commit is on `origin/develop` and that its `gate` check concluded `success`. Otherwise it stops.
3. The same workflow applies only with the environment name typed as confirmation and approval from the `staging` environment's reviewers.
4. `scripts/deploy/platform.sh images` refuses a dirty tree or a commit not on `origin/develop`, so a local build cannot publish unreviewed code.

What does not block yet: a merge to `develop` with a failing gate, because neither repository has branch protection. The check is visible on the pull request; enforcing it is one setting.

## Cross-repository compatibility

The console repository pins the platform revision it is tested against in `.platform-revision` (a full commit SHA on the platform's `develop`). Its CI checks out exactly that revision and runs the browser suite against it. A platform change that breaks the console is found when the pin is advanced, in a pull request that shows both.

Dependency order for a change that spans both: merge the platform, then advance the pin in the console.

## Doubles, and where they stop

Every suite here runs offline. Doubles stand at the SDK edge only: DynamoDB, S3, Secrets Manager, Bedrock, PostgreSQL, the identity provider's key set, and the external connectors. Everything inside that edge is the code that ships. What no gate covers is listed as live checks in [acceptance tracking](../operations/acceptance-tracking.md).
