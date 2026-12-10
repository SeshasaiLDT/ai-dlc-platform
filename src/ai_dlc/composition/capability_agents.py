"""Production composition for one hosted capability agent (Epic AIDLC-9, review finding 4).

One process hosts exactly one capability. Strict environment configuration selects which, and the
hosted agent is the same ``CapabilityAgent`` class the evaluation and e2e tests exercise, wired
to the platform's real services on every invocation:

    authenticated A2A request
      -> bearer authentication (receiving boundary)
      -> ``CapabilityTrustResolver``: the principal comes from authentication, the initiative from
         the request only as a *selection* validated against membership, the execution from the
         platform's own state; serialized permissions are never read
      -> ``CapabilityAgent.execute`` with a per-invocation ``Bound`` (governed gateway, knowledge,
         workspace, artifact, check-record and model services for this initiative only)

Nothing here creates a cloud client, table, bucket, queue or credential. Operators supply every
external dependency through ``CapabilityHostDependencies`` (see the architecture document for the
exact list). Nothing here knows a team, repository, project or resource name.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import re
import sys
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from a2a.server.agent_execution import RequestContext
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.types import AgentCard, AgentInterface, Task
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT
from google.protobuf import json_format
from pydantic import Field, field_validator

from ai_dlc.adapters.capability_agents.host import CapabilityHostApp
from ai_dlc.adapters.capability_agents.tasks import (
    HostedA2AExecutor,
    OwnedTaskStore,
    principal_owner,
    stamp_of,
)
from ai_dlc.application.agent_harness import (
    AgentContext,
    ContextAssembler,
    EstimatingTokenCounter,
    McpClient,
    ModelCapability,
    OperationCategory,
    ResilientExecutor,
    RetryPolicy,
    build_a2a_handler,
    create_agent_context,
)
from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.agent_registry import AgentManifest
from ai_dlc.application.authentication import AuthenticationService, BearerCredential
from ai_dlc.application.capability_agents.artifacts import ArtifactServiceReader
from ai_dlc.application.capability_agents.base import AgentServices, Bound, CapabilityAgent
from ai_dlc.application.capability_agents.catalog import capability_manifest
from ai_dlc.application.capability_agents.change_impact import ChangeImpactAgent
from ai_dlc.application.capability_agents.checks import CheckRecordStore
from ai_dlc.application.capability_agents.code_analysis import CodeAnalysisAgent
from ai_dlc.application.capability_agents.implementation import (
    ImplementationAgent,
    ImplementationExtras,
)
from ai_dlc.application.capability_agents.investigation import InvestigationAgent
from ai_dlc.application.capability_agents.settings import CapabilitySettingsProvider
from ai_dlc.application.capability_agents.tools import READ_ONLY_WORKSPACE, ReadOnlyToolProvider
from ai_dlc.application.capability_agents.verification import (
    GeneratorProvenanceSource,
    ReviewRecorder,
    VerificationAgent,
    VerificationExtras,
)
from ai_dlc.application.gateway import AuthenticatedRuntimeSelection, GatewayToolProvider
from ai_dlc.application.gateway.context import GatewayContextResolver, TrustedGatewayContext
from ai_dlc.application.knowledge.harness import KnowledgeToolProvider
from ai_dlc.application.local_workspace import LocalWorkspaceToolProvider
from ai_dlc.application.model_governance import GovernedModelClient, GovernedModelProvider
from ai_dlc.application.review import ReviewRequirements
from ai_dlc.domain.identity import Capability, Principal

ENV_PREFIX = "AIDLC_CAPABILITY_"
_NAMESPACE = "ai_dlc"
_AGENTS: Mapping[Capability, type[CapabilityAgent]] = {
    Capability.INVESTIGATION: InvestigationAgent,
    Capability.CHANGE_IMPACT: ChangeImpactAgent,
    Capability.CODE_ANALYSIS: CodeAnalysisAgent,
    Capability.IMPLEMENTATION: ImplementationAgent,
    Capability.VERIFICATION: VerificationAgent,
}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class HostConfigError(ValueError):
    """Invalid or unknown host configuration. Messages never include values."""


class CapabilityHostConfig(ContractModel):
    capability: Capability
    # The A2A endpoint advertised in the registry manifest and Agent Card.
    public_url: str = Field(min_length=8, max_length=512)
    # Resource-resolution environment name the platform's bindings are registered under.
    resource_environment: str = Field(min_length=1, max_length=64)
    agent_version: str = Field(default="1.0.0", min_length=1, max_length=32)
    bind_host: str = "127.0.0.1"
    # Path of the A2A JSON-RPC endpoint. AgentCore's A2A contract serves it at "/" on port 9000.
    endpoint_path: str = Field(default="/a2a", pattern=r"^/[A-Za-z0-9/_-]{0,63}$")
    bind_port: int = Field(default=8080, ge=1, le=65535)
    # Hard ceiling for one invocation; a caller's deadline can only shorten it.
    max_invocation_seconds: float = Field(default=900.0, gt=0, le=3600)
    io_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    max_context_tokens: int = Field(default=60000, ge=2000)
    reserved_output_tokens: int = Field(default=4000, ge=256)
    # Reject invocations whose session is not a known platform execution (recommended).
    require_known_execution: bool = True

    @field_validator("public_url")
    @classmethod
    def https(cls, value: str) -> str:
        if not value.startswith(("https://", "http://localhost", "http://127.0.0.1")):
            raise ValueError("public_url must be https (loopback http allowed for local runs)")
        return value

    @field_validator("resource_environment")
    @classmethod
    def identifier(cls, value: str) -> str:
        if not _ID.fullmatch(value):
            raise ValueError("invalid environment name")
        return value


_ENV_FIELDS = {
    "CAPABILITY": "capability",
    "PUBLIC_URL": "public_url",
    "RESOURCE_ENVIRONMENT": "resource_environment",
    "AGENT_VERSION": "agent_version",
    "BIND_HOST": "bind_host",
    "ENDPOINT_PATH": "endpoint_path",
    "BIND_PORT": "bind_port",
    "MAX_INVOCATION_SECONDS": "max_invocation_seconds",
    "IO_TIMEOUT_SECONDS": "io_timeout_seconds",
    "MAX_CONTEXT_TOKENS": "max_context_tokens",
    "RESERVED_OUTPUT_TOKENS": "reserved_output_tokens",
    "REQUIRE_KNOWN_EXECUTION": "require_known_execution",
}
# Not part of the model: where the operator's wiring lives ("package.module:callable").
DEPENDENCIES_KEY = "DEPENDENCIES"


def load_host_config(environ: Mapping[str, str]) -> CapabilityHostConfig:
    """Strict: every ``AIDLC_CAPABILITY_*`` variable must be known, and values must validate."""
    values: dict[str, Any] = {}
    for key, raw in environ.items():
        if not key.startswith(ENV_PREFIX):
            continue
        name = key[len(ENV_PREFIX) :]
        if name == DEPENDENCIES_KEY:
            continue
        field = _ENV_FIELDS.get(name)
        if field is None:
            raise HostConfigError(f"unknown configuration variable {key}")
        values[field] = raw
    if "require_known_execution" in values:
        flag = values["require_known_execution"].strip().lower()
        if flag not in ("true", "false"):
            raise HostConfigError("AIDLC_CAPABILITY_REQUIRE_KNOWN_EXECUTION must be true or false")
        values["require_known_execution"] = flag == "true"
    try:
        return CapabilityHostConfig.model_validate(values)
    except ValueError as error:
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in error.errors()})
        raise HostConfigError(f"invalid host configuration: {', '.join(fields)}") from None


class ExecutionDirectory(Protocol):
    """Trusted platform lookup from an execution to the workspace task that owns it."""

    def task_for(self, initiative_id: str, execution_id: str) -> tuple[str, str] | None:
        """``(workspace_id, task_id)`` or ``None`` when the platform has no such execution."""


class WorkspaceExecutionDirectory:
    """Backed by the operational ``WorkspaceRepository`` reverse reference."""

    def __init__(self, repository) -> None:
        self._repository = repository

    def task_for(self, initiative_id: str, execution_id: str) -> tuple[str, str] | None:
        reference = self._repository.find_task_reference(initiative_id, execution_id)
        return None if reference is None else (reference.workspace_id, reference.task_id)


@dataclass(frozen=True)
class WriteApproval:
    approval_id: str | None = None
    approved_commits: frozenset[tuple[str, str]] = frozenset()


class ApprovalLookup(Protocol):
    """Trusted lookup of the human approval granted for this task's writes, if any."""

    def approval_for(self, context: AgentContext, task_id: str) -> WriteApproval: ...


class NoApproval:
    """Default: no approval. Gated writes report ``approval_required``; nothing is bypassed."""

    def approval_for(self, context: AgentContext, task_id: str) -> WriteApproval:
        return WriteApproval()


@dataclass(frozen=True)
class CapabilityHostDependencies:
    """Everything external. The operator constructs these; this module creates none of them."""

    # Receiving boundary: validates a bearer credential into a Principal (raises on failure).
    authentication: AuthenticationService
    # Initiative membership + role resolution (the same resolver the gateway uses).
    contexts: GatewayContextResolver
    settings: CapabilitySettingsProvider
    # Model governance: the shared governed client and the registry reader behind it.
    model_client: GovernedModelClient
    model_registry: Any
    # Shared, durable idempotency store for the resilient executor (not in-memory in production).
    idempotency_store: Any
    # Governed enterprise gateway runtime (Jira/Git/ServiceNow ... reads), always required.
    gateway_runtime: Any
    knowledge: Any | None = None
    # Implementation only:
    workspace_handler: Any | None = None
    check_records: CheckRecordStore | None = None
    approvals: ApprovalLookup = NoApproval()
    # Artifact service (Implementation reads designs, Verification reads subjects).
    artifacts: Any | None = None
    # Verification only:
    generators: GeneratorProvenanceSource | None = None
    review_recorder: ReviewRecorder | None = None
    # Platform state:
    executions: ExecutionDirectory | None = None
    # Telemetry: a ``TelemetryProvider`` (for example Fanout(Tracing, Metrics)); none leaks content.
    telemetry: Any | None = None
    task_store: TaskStore | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)


class CapabilityTrustResolver:
    """Builds the trusted ``AgentContext`` for a request that has already been authenticated."""

    def __init__(self, config: CapabilityHostConfig, deps: CapabilityHostDependencies) -> None:
        self._config, self._deps = config, deps
        self._events: weakref.WeakValueDictionary[str, asyncio.Event] = (
            weakref.WeakValueDictionary()
        )

    def __call__(self, request: RequestContext) -> AgentContext:
        principal = request.call_context.state.get("principal")
        if not isinstance(principal, Principal):
            raise PermissionError("unauthenticated")
        if request.message is None:  # cancellation: no SendMessage lineage envelope exists
            # The host already proved ownership from the persisted task and put the persisted
            # initiative in the call state; membership and capability are re-checked here.
            initiative = request.call_context.state.get("initiative_id")
            task_id, context_id = request.task_id, request.context_id
            if not (isinstance(initiative, str) and task_id and context_id):
                raise PermissionError("unknown task")
            envelope = self._control_envelope(task_id, context_id, initiative)
            return self._context(principal, envelope, task_id)
        return self._context(principal, (request.metadata or {}).get(_NAMESPACE), request.task_id)

    def preflight(self, principal: Principal, request: Any) -> dict[str, Any]:
        """Admit or reject at the receiving boundary, before the SDK starts any task.

        Raises ``PermissionError`` (not a member, capability not granted, unknown execution) or
        ``ValueError`` (malformed lineage). The same checks run again when the context is bound.
        """
        metadata = json_format.MessageToDict(request.metadata) if request.metadata else {}
        envelope = metadata.get(_NAMESPACE)
        self._context(principal, envelope, "preflight")
        return {"initiative_id": envelope["initiative_id"]}

    def authorize_task(self, principal: Principal, task: Task) -> dict[str, Any]:
        """Re-authorize control of a stored task from its persisted stamp (not the payload)."""
        owner, initiative = stamp_of(task)
        if owner != principal_owner(principal) or initiative is None:
            raise PermissionError("not the task owner")
        self._context(
            principal, self._control_envelope(task.id, task.context_id, initiative), task.id
        )
        return {"initiative_id": initiative}

    @staticmethod
    def _control_envelope(task_id: str, context_id: str, initiative: str) -> dict[str, Any]:
        # Lineage identifiers for control are derived from the persisted task; cancellation needs
        # only identity and initiative, and the task id is already a bounded SDK identifier.
        return {
            "initiative_id": initiative,
            "request_id": task_id,
            "correlation_id": task_id,
            "trace_id": task_id,
            "session_id": context_id,
        }

    def _context(self, principal: Principal, envelope: Any, task_id: str | None) -> AgentContext:
        if not isinstance(envelope, dict):
            raise ValueError("lineage envelope required")
        initiative = envelope.get("initiative_id")
        ids = {
            key: envelope.get(key)
            for key in ("request_id", "correlation_id", "trace_id", "session_id")
        }
        if not isinstance(initiative, str) or not all(
            isinstance(value, str) and _ID.fullmatch(value) for value in ids.values()
        ):
            raise ValueError("invalid lineage identifiers")
        # The claimed initiative is only a selection: membership and roles decide.
        try:
            resolved = self._deps.contexts.resolve(
                AuthenticatedRuntimeSelection(
                    principal, initiative, self._config.resource_environment, ids["correlation_id"]
                )
            )
        except Exception:
            raise PermissionError("initiative not available to this principal") from None
        if self._config.capability not in resolved.resolution.authorization.capabilities:
            raise PermissionError("capability not granted")
        if self._config.require_known_execution and (
            self._deps.executions is None
            or self._deps.executions.task_for(initiative, ids["session_id"]) is None
        ):
            raise PermissionError("unknown execution")
        now = self._deps.clock()
        deadline = now + timedelta(seconds=self._config.max_invocation_seconds)
        claimed = envelope.get("deadline")
        if isinstance(claimed, str):
            try:
                stated = datetime.fromisoformat(claimed)
            except ValueError:
                raise ValueError("invalid deadline") from None
            if stated.tzinfo is None:
                raise ValueError("invalid deadline")
            deadline = min(deadline, stated)  # a caller can only shorten
        if not task_id:
            raise ValueError("task id required")
        event = self._events.get(task_id)
        if event is None:
            event = asyncio.Event()
            self._events[task_id] = event
        return create_agent_context(
            task_id=task_id,
            authorization=resolved.resolution.authorization,
            request_id=ids["request_id"],
            correlation_id=ids["correlation_id"],
            trace_id=ids["trace_id"],
            session_id=ids["session_id"],
            deadline=deadline,
            cancellation_event=event,
        )


class CapabilityHost:
    """The assembled, runnable host for one capability."""

    def __init__(self, config: CapabilityHostConfig, deps: CapabilityHostDependencies) -> None:
        self._validate(config, deps)
        self.config, self.deps = config, deps
        self.resolver = CapabilityTrustResolver(config, deps)
        retry = RetryPolicy(max_attempts=2, base_delay_seconds=0.2, max_delay_seconds=2.0)
        self.services = AgentServices(
            bind=self._bind,
            assembler=ContextAssembler(
                ModelCapability(
                    model_id=f"{config.capability.value}-governed",
                    max_context_tokens=config.max_context_tokens,
                    reserved_output_tokens=config.reserved_output_tokens,
                    reserved_tool_schema_tokens=1500,
                ),
                EstimatingTokenCounter(),
            ),
            executor=ResilientExecutor(
                {category: retry for category in OperationCategory}, store=deps.idempotency_store
            ),
            settings=deps.settings,
            telemetry=deps.telemetry,
            clock=deps.clock,
            agent_version=config.agent_version,
            review_ceiling=self._review_ceiling,
            io_timeout_seconds=config.io_timeout_seconds,
        )
        self.adapter = HostedA2AExecutor(self.agent, self.resolver)
        self.manifest = capability_manifest(
            config.capability, endpoint=config.public_url, agent_version=config.agent_version
        )
        self.card = self._card(self.manifest)
        # Ownership is enforced on top of whichever (shared) store is injected.
        self.tasks = OwnedTaskStore(deps.task_store or InMemoryTaskStore())
        self.handler = build_a2a_handler(self.adapter, self.card, self.tasks)
        self.app = CapabilityHostApp(
            self.handler,
            self._authenticate,
            self.resolver.preflight,
            self.resolver.authorize_task,
            self.tasks,
            endpoint_path=config.endpoint_path,
            agent_card=json_format.MessageToDict(self.card),
        )

    # -- wiring ----------------------------------------------------------------------------

    @staticmethod
    def _validate(config: CapabilityHostConfig, deps: CapabilityHostDependencies) -> None:
        capability = config.capability
        missing = []
        if (
            capability in (Capability.IMPLEMENTATION, Capability.CODE_ANALYSIS)
            and deps.workspace_handler is None
        ):
            missing.append("workspace_handler")
        if capability is Capability.IMPLEMENTATION and deps.check_records is None:
            missing.append("check_records")
        if capability is Capability.VERIFICATION:
            for name in ("artifacts", "generators", "check_records"):
                if getattr(deps, name) is None:
                    missing.append(name)
        if config.require_known_execution and deps.executions is None:
            missing.append("executions")
        if missing:
            raise HostConfigError(f"missing dependencies: {', '.join(missing)}")

    def agent(self) -> CapabilityAgent:
        return _AGENTS[self.config.capability](self.services)

    def _authenticate(self, credential: BearerCredential) -> Principal:
        return self.deps.authentication.authenticate(credential)

    def _trusted(self, context: AgentContext) -> TrustedGatewayContext:
        scope = None
        if self.deps.executions is not None:
            scope = self.deps.executions.task_for(context.initiative_id, context.session_id)
        approval = (
            self.deps.approvals.approval_for(context, scope[1])
            if scope is not None
            else WriteApproval()
        )
        remaining = (
            max(1.0, (context.deadline - self.deps.clock()).total_seconds())
            if context.deadline
            else self.config.max_invocation_seconds
        )
        return self.deps.contexts.resolve(
            AuthenticatedRuntimeSelection(
                context.principal,
                context.initiative_id,
                self.config.resource_environment,
                context.correlation_id,
                workspace_id=scope[0] if scope else None,
                task_id=context.task_id,
                approval_id=approval.approval_id,
                approved_commits=approval.approved_commits,
                timeout_seconds=min(remaining, 60.0),
            )
        )

    def _review_ceiling(self, context: AgentContext) -> int | None:
        if self.config.capability is not Capability.VERIFICATION:
            return None
        return self._trusted(context).resolution.profile.review.maximum_review_attempts

    def _bind(self, context: AgentContext) -> Bound:
        trusted = self._trusted(context)
        profile = trusted.resolution.profile
        providers: list[Any] = [GatewayToolProvider(self.deps.gateway_runtime, trusted)]
        if self.deps.knowledge is not None:
            providers.append(KnowledgeToolProvider(self.deps.knowledge))
        capability = self.config.capability
        if capability is Capability.IMPLEMENTATION:
            providers.append(LocalWorkspaceToolProvider(self.deps.workspace_handler, trusted))
        elif capability is Capability.CODE_ANALYSIS:
            # Read-only at the trusted boundary: only prepare/list/read/status/diff are reachable.
            providers.append(
                ReadOnlyToolProvider(
                    LocalWorkspaceToolProvider(self.deps.workspace_handler, trusted),
                    READ_ONLY_WORKSPACE,
                )
            )
        # One provider per invocation: it counts calls and remembers which deployment answered.
        model = GovernedModelProvider(
            self.deps.model_client,
            self.deps.model_registry,
            profile=profile,
            initiative_revision=trusted.initiative_revision,
        )
        reader = ArtifactServiceReader(self.deps.artifacts) if self.deps.artifacts else None
        extras: Any = None
        if capability is Capability.IMPLEMENTATION:
            extras = ImplementationExtras(artifacts=reader, checks=self.deps.check_records)
        elif capability is Capability.VERIFICATION:
            extras = VerificationExtras(
                reader,
                self.deps.generators,
                model,
                ReviewRequirements.from_policy(profile.review),
                self.deps.review_recorder,
                self.deps.check_records,
            )
        return Bound(
            tools=McpClient(tuple(providers)),
            model=model,
            profile=profile,
            initiative_revision=trusted.initiative_revision,
            extras=extras,
        )

    @staticmethod
    def _card(manifest: AgentManifest) -> AgentCard:
        # Built exactly as the orchestrator builds the card it resolves from the registry.
        return AgentCard(
            name=manifest.name,
            description=manifest.description,
            version=manifest.agent_version,
            supported_interfaces=[
                AgentInterface(
                    url=manifest.a2a_endpoint,
                    protocol_binding=manifest.a2a_protocol_binding,
                    protocol_version=manifest.a2a_protocol_version or PROTOCOL_VERSION_CURRENT,
                )
            ],
            default_input_modes=["application/json"],
            default_output_modes=["application/json"],
        )

    def register(self, registry) -> AgentManifest:
        """Publish this host's manifest through the existing registry (no orchestrator change).

        Call it once the host is serving: it records the health observed at this moment. A
        deployment keeps health current with the registry's own health operation.
        """
        manifest = capability_manifest(
            self.config.capability,
            endpoint=self.config.public_url,
            agent_version=self.config.agent_version,
            health={"status": "healthy", "checked_at": self.deps.clock()},
        )
        return registry.register(manifest)


# -- runnable entry point ----------------------------------------------------------------------


def load_dependencies(spec: str, environ: Mapping[str, str]) -> CapabilityHostDependencies:
    """``package.module:callable`` returning ``CapabilityHostDependencies`` (operator wiring)."""
    module_name, separator, attribute = spec.partition(":")
    if not separator or not module_name or not attribute:
        raise HostConfigError("dependencies must be 'package.module:callable'")
    try:
        factory = getattr(importlib.import_module(module_name), attribute)
        deps = factory(environ)
    except HostConfigError:
        raise
    except Exception:
        raise HostConfigError("dependency factory failed") from None
    if not isinstance(deps, CapabilityHostDependencies):
        raise HostConfigError("dependency factory must return CapabilityHostDependencies")
    return deps


def build_host(environ: Mapping[str, str]) -> CapabilityHost:
    spec = environ.get(f"{ENV_PREFIX}{DEPENDENCIES_KEY}")
    if not spec:
        raise HostConfigError(f"{ENV_PREFIX}{DEPENDENCIES_KEY} is required")
    return CapabilityHost(load_host_config(environ), load_dependencies(spec, environ))


def serve_with_uvicorn(app, host: str, port: int) -> None:
    try:
        import uvicorn  # the optional ``runtime`` extra
    except ImportError:
        raise HostConfigError("uvicorn is required: install the 'runtime' extra") from None
    uvicorn.run(app, host=host, port=port, log_level="warning")


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    serve: Callable[[Any, str, int], None] = serve_with_uvicorn,
) -> int:
    """``python -m ai_dlc.composition.capability_agents`` — host one capability agent."""
    del argv  # all configuration is environmental; arguments are intentionally not accepted
    try:
        host = build_host(dict(environ if environ is not None else __import__("os").environ))
    except HostConfigError as error:
        print(json.dumps({"error": "configuration_invalid", "detail": str(error)}), file=sys.stderr)
        return 2
    serve(host.app, host.config.bind_host, host.config.bind_port)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
