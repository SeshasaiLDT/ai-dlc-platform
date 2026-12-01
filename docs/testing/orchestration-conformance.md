# Orchestration conformance (AIDLC-59)

Run the reusable offline suite with:

```sh
.venv/bin/pytest -q tests/test_orchestration_conformance.py
```

`tests/support/orchestration.py` composes the real initiative registry, membership
and audited authorization services, agent registry, shared orchestrator dispatch,
SQLite planning/execution repositories and recovery service. Its transport double
connects the real A2AClient to the real A2AServerAdapter using official SDK
RequestContext, SendMessageRequest, Task and StreamResponse objects. The harness
uses a separate authenticated in-process transport context; serialized identity
or permission hints never grant authority. It makes no network/model/AWS calls.

To evaluate another capability agent, supply its AgentLifecycle factory to
`OrchestrationConformance.register(agent_id, capability, factory)`. Registration
provides the transport endpoint and manifest metadata; no orchestrator catalog or
source edit is needed. Use the fixture's input/output schemas or explicitly adapt
the fixture contract for the participant. The provided ContractAgent supports
success, exception, blocked-until-timeout and schema-malformed modes. Factories
produce isolated lifecycle instances for every server invocation.

The suite proves dynamic registration and endpoint resolution, single-agent
round trips, durable multi-agent dependency execution, whole-output bindings,
parent/child task identities, correlation/trace preservation and evidence/source
retention. It covers agent failures, deadlines, malformed output/input, denied
capabilities, permission-filtered substitutes and authorization revoked after
plan acceptance. A discovered failure-normalization gap is fixed: an unknown
terminal agent error becomes `remote_execution_failed`, while successful output
violating schemas remains `invalid_output`; private agent diagnostics are omitted.

The normal Python CI workflow includes this file in its full pytest run. It is
also marked `contract`, alongside existing integration contracts. Run lint and
formatting checks plus the full suite before merging participant changes.
These tests establish compatibility with the implemented A2A 1.0 terminal subset;
they do not certify every A2A feature, remote auth-provider deployment, live AWS
hosting, production storage, or a capability agent's domain correctness.
