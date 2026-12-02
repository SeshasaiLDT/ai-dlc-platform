"""Offline model and tool doubles for contract evaluation. Nothing here calls a live service."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from ai_dlc.application.agent_harness import (
    AgentContext,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
    ModelRole,
)
from ai_dlc.application.review import ModelProvenance


def _result(context: AgentContext, *, output=None, error: str | None = None) -> ExecutionResult:
    return ExecutionResult(
        status=ExecutionStatus.FAILED if error else ExecutionStatus.SUCCEEDED,
        request_id=context.request_id,
        correlation_id=context.correlation_id,
        trace_id=context.trace_id,
        output=None if error else output,
        error=ExecutionError(code=error, message=error) if error else None,
    )


class ScriptedModel:
    """Returns controlled replies. It stands in for a model: it says nothing about model quality."""

    def __init__(self, replies: list[dict]) -> None:
        self._replies = [json.dumps(item) for item in replies]
        self.calls = 0

    async def invoke_model(
        self, role: str, request: Invocation, *, context: AgentContext
    ) -> ExecutionResult:
        self.calls += 1
        if not self._replies:
            return _result(context, error="model_script_exhausted")
        return _result(context, output={"text": self._replies.pop(0)})


class ScriptedTools:
    """Canned governed-tool results by tool name: an output object, or ``{"error": code}``."""

    def __init__(self, tools: dict[str, dict]) -> None:
        self._tools = tools

    async def list_tools(self, *, context: AgentContext):
        return tuple({"name": name, "inputSchema": {"type": "object"}} for name in self._tools)

    async def invoke_tool(self, name: str, request: Invocation, *, context: AgentContext):
        outcome = self._tools[name]
        if "error" in outcome:
            return _result(context, error=str(outcome["error"]))
        return _result(context, output=outcome)


class FixedArtifacts:
    """Serves artifact snapshots by id (see ``ArtifactReader``)."""

    def __init__(self, snapshots: dict) -> None:
        self._snapshots = snapshots

    async def read(self, artifact_id: str, context: AgentContext):
        return self._snapshots.get(artifact_id)


class FixedGenerators:
    def __init__(self, provenance: ModelProvenance | None) -> None:
        self._provenance = provenance

    async def generator_for(self, subject, context):
        return self._provenance


class ReviewerModel(ScriptedModel):
    """A reviewer-role double with fixed, registry-style provenance for the independence check."""

    def __init__(self, replies: list[dict], provenance: ModelProvenance) -> None:
        super().__init__(replies)
        self._provenance = provenance
        self._answered = False

    def bind_reviewer(self, constraints) -> ReviewerModel:
        self._constraints = constraints
        return self

    async def invoke_model(self, role, request, *, context):
        result = await super().invoke_model(role, request, context=context)
        self._answered = result.status is ExecutionStatus.SUCCEEDED
        return result

    def reviewer_provenance(self, execution_ref: str) -> ModelProvenance | None:
        if not self._answered:
            return None
        return self._provenance.model_copy(update={"execution_ref": execution_ref})


def provenance(deployment: str, family: str, provider: str, role=ModelRole.INDEPENDENT_REVIEWER):
    return ModelProvenance(
        deployment_id=deployment,
        model_identifier=f"{deployment}-model",
        model_family=family,
        provider_id=provider,
        role=role,
        registry_revision=1,
        execution_ref="eval-exec",
    )


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
