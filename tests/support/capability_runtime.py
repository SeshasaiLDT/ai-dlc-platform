"""Offline runtime doubles for capability-agent tests: scripted model, scripted governed tools.

Only the model and tool *providers* are doubles. Validation, limits, context assembly, the
resilient executor, structured-output parsing and result shaping are the real application code.
"""

import json
from datetime import UTC, datetime, timedelta

from ai_dlc.application.agent_harness import (
    AgentContext,
    ContextAssembler,
    EstimatingTokenCounter,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    InMemoryIdempotencyStore,
    Invocation,
    ModelCapability,
    OperationCategory,
    ResilientExecutor,
    RetryPolicy,
    create_agent_context,
)
from ai_dlc.application.capability_agents.base import AgentServices, Bound
from ai_dlc.application.capability_agents.settings import (
    CapabilityPolicy,
    InitiativeCapabilitySettings,
    IterationLimits,
    StaticCapabilitySettings,
)
from ai_dlc.domain.identity import Capability
from support.enterprise import EnterpriseWorld

NOW = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)


def tool_step(name, **arguments):
    return json.dumps({"action": "tool", "tool": name, "arguments": arguments})


def final_step(**payload):
    payload.setdefault("summary", "analysis complete")
    return json.dumps({"action": "final", "output": payload})


def result(context, *, output=None, error=None, status=None, metadata=None):
    ok = error is None
    return ExecutionResult(
        status=status or (ExecutionStatus.SUCCEEDED if ok else ExecutionStatus.FAILED),
        request_id=context.request_id,
        correlation_id=context.correlation_id,
        trace_id=context.trace_id,
        output=output if ok else None,
        error=None if ok else ExecutionError(code=error, message="failed"),
        metadata=metadata,
    )


class ScriptedModel:
    """Returns the next scripted reply. A reply may be text, an ExecutionResult or a callable."""

    def __init__(self, *replies, repeat_last=False):
        self.replies, self.repeat_last = list(replies), repeat_last
        self.calls = []

    async def invoke_model(self, role, request, *, context):
        self.calls.append((role, request.input["prompt"], request.metadata))
        if not self.replies:
            raise AssertionError("model called more often than scripted")
        reply = (
            self.replies[0] if self.repeat_last and len(self.replies) == 1 else self.replies.pop(0)
        )
        if callable(reply):
            reply = reply(context)
        if isinstance(reply, ExecutionResult):
            return reply
        return result(context, output={"text": reply})


class ScriptedTools:
    """A ToolProvider with named handlers; handlers return an output dict or an error code."""

    def __init__(self, handlers=None):
        self.handlers = dict(handlers or {})
        self.calls = []

    async def list_tools(self, *, context):
        return tuple({"name": n, "inputSchema": {"type": "object"}} for n in self.handlers)

    async def invoke_tool(self, name, request, *, context):
        self.calls.append((name, request.input))
        handler = self.handlers[name]
        outcome = handler(request.input, context) if callable(handler) else handler
        if isinstance(outcome, ExecutionResult):
            return outcome
        if isinstance(outcome, str):
            return result(context, error=outcome)
        return result(context, output=outcome)


class RecordingTelemetry:
    def __init__(self):
        self.events, self.metrics, self.errors = [], [], []

    def record_event(self, name, *, context):
        self.events.append(name)

    def record_metric(self, name, value, *, context):
        self.metrics.append((name, value))

    def record_error(self, error, *, context):
        self.errors.append(error.code)


class FakeClock:
    def __init__(self, start=NOW):
        self.now, self.reads = start, 0

    def __call__(self):
        self.reads += 1
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def settings_for(
    initiative_id,
    *,
    environment="non_production",
    limits=None,
    allowed_tools=None,
    capabilities=None,
):
    policy = CapabilityPolicy(limits=limits or IterationLimits(), allowed_tools=allowed_tools)
    return InitiativeCapabilitySettings(
        initiative_id=initiative_id,
        environment_class=environment,
        capabilities=capabilities or {c: policy for c in Capability},
    )


def make_services(
    model,
    tools,
    *,
    settings,
    telemetry=None,
    clock=None,
    extras=None,
    max_context_tokens=60000,
    review_ceiling=None,
):
    retry = RetryPolicy(max_attempts=2, base_delay_seconds=0.001, max_delay_seconds=0.002)
    return AgentServices(
        bind=lambda context: Bound(tools=tools, model=model, extras=extras),
        assembler=ContextAssembler(
            ModelCapability(
                model_id="test-model",
                max_context_tokens=max_context_tokens,
                reserved_output_tokens=1000,
                reserved_tool_schema_tokens=200,
            ),
            EstimatingTokenCounter(),
        ),
        executor=ResilientExecutor(
            {c: retry for c in OperationCategory}, store=InMemoryIdempotencyStore()
        ),
        settings=StaticCapabilitySettings((settings,)),
        telemetry=telemetry,
        clock=clock or FakeClock(),
        review_ceiling=(lambda _: review_ceiling),
    )


class Runtime:
    """One enterprise world plus a trusted AgentContext factory."""

    def __init__(self, index=0, **world_kwargs):
        self.world = EnterpriseWorld(**world_kwargs)
        self.index = index

    @property
    def initiative_id(self):
        return self.world.profiles[self.index].initiative.id

    def context(self, **kwargs) -> AgentContext:
        trusted = self.world.context(self.index)
        kwargs.setdefault("task_id", "task-1")
        kwargs.setdefault("request_id", "req-1")
        kwargs.setdefault("correlation_id", "corr-1")
        kwargs.setdefault("trace_id", "trace-1")
        kwargs.setdefault("session_id", "sess-1")
        return create_agent_context(authorization=trusted.resolution.authorization, **kwargs)


def invocation(**input_fields):
    input_fields.setdefault("objective", "find the cause")
    return Invocation(input=input_fields)
