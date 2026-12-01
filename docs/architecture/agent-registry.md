# Agent registry and capability manifest (AIDLC-53)

`ai_dlc.application.agent_registry.AgentManifest` is the versioned discovery
contract for independently deployed agents. `manifest_version` versions the
contract shape (SemVer); `agent_version` versions the agent implementation.
Registry `revision` versions each stored update. The manifest carries stable
identity, human-readable metadata, capability names, an A2A HTTP(S) endpoint,
Draft 2020-12 input and output JSON Schemas, permission labels, and health
metadata. Schemas are checked at registration and external `$ref` values are
rejected.

`AgentRegistryReader.discover` gives a caller a deterministic snapshot filtered
by requested capabilities, the caller's allowed permission labels, enabled
state, and health. Permission labels are descriptive requirements; a manifest
does not grant access. The caller must supply trusted policy-derived allowed
permissions. The current `InMemoryAgentRegistryRepository` is for local use and
tests; deployments need a shared repository adapter implementing the same port
before separately running orchestrators and agents can see common registrations.

The existing A2A harness remains responsible for protocol cards and transport.
The registry does not deploy agents, authenticate transport, perform health
probes, or implement orchestrator routing. AIDLC-54 owns the enterprise runtime.
To add an agent, register a manifest through `AgentRegistry`; consumers discover
it by ID and capability without maintaining an orchestrator-side agent catalog.

## Agent readiness and compatibility (AIDLC-58)

Discovery and dispatch share `ReadinessPolicy` and `eligibility_reasons`.
An enabled agent needs a timestamped healthy/degraded observation within 300 seconds
by default. Unknown, unhealthy, unobserved, stale and future-dated observations
fail closed. Configure `allow_degraded=False` or a tighter health age where needed.
Existing registrations without observations must be refreshed before use.

Manifest contract major 1 and A2A 1.0 JSONRPC are supported. Optional manifest
`a2a_protocol_version` and `a2a_protocol_binding` fields default to those existing
wire conventions. Unsupported metadata may be stored for diagnosis but cannot
participate. Trusted `required_agent_majors` maps capabilities to compatible agent
implementation major versions; capabilities and their schemas version with the
agent manifest. Absent an implementation constraint, any valid agent SemVer is
eligible. Configure the registry and orchestrator with the same trusted policy.
Request fields do not control compatibility or allowed permissions.

`registry.health(agent_id, allowed_permissions=..., required_capabilities=...)`
returns observation, eligibility, exclusion reasons and revision without exposing
endpoints or private diagnostics. Unknown/unauthorized IDs both return None.
`observe_health` is a trusted monitor entry point with expected-revision checking,
nondecreasing observation timestamps and no future observations. It updates the
existing manifest record atomically through the existing repository port. A
production monitor must supply observations and use shared registry storage;
this ticket does not provision probes or imply process-local storage is shared.

Planning uses the current filtered registry. Dispatch repeats readiness checks
immediately before the existing input/permission/transport gates. Health can still
change after that snapshot; a transport failure remains explicit, without a
substitute-agent fallback. A compatible agent lacking permission cannot replace
an unavailable agent. Multiple eligible agents retain the existing explicit
ambiguity error. `include_unhealthy=True` is diagnostic-only: it bypasses health
filters, not version/capability/permission filters, and dispatch always rechecks.
