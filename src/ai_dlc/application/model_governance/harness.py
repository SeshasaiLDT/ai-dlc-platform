"""Adapt ``GovernedModelClient`` to the harness ``ModelProvider`` port.

Every model call an agent makes is then routed by role through the model registry, admitted against
budget and quota, accounted, and (for the reviewer role) restricted to deployments that satisfy the
independence requirements. Reviewer independence comes from trusted generator provenance and the
initiative review policy, never from a request field. If it cannot be established the call fails
closed with ``independence_unverifiable``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ai_dlc.application.agent_harness import (
    AgentContext,
    DataClassification,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
    ModelRole,
    ModelSelectionRequest,
)
from ai_dlc.application.model_registry import ModelRegistryReader
from ai_dlc.domain.initiative import InitiativeProfile

from .client import GovernedModelClient, GovernedOutcome
from .fallback import ReviewerConstraints


@dataclass
class ModelCallRecord:
    """What the trusted layer observed about the most recent successful call."""

    role: str
    deployment_id: str | None = None
    registry_revision: int | None = None


class GovernedModelProvider:
    """One instance per invocation: it counts calls and remembers which deployment answered."""

    def __init__(
        self,
        client: GovernedModelClient,
        registry: ModelRegistryReader,
        *,
        profile: InitiativeProfile,
        initiative_revision: int,
        data_classification: DataClassification = DataClassification.INTERNAL,
        max_output_tokens: int = 4096,
        reviewer: ReviewerConstraints | None = None,
        request_cost_limit: Decimal | None = None,
    ) -> None:
        self._client = client
        self._registry = registry
        self._profile = profile
        self._revision = initiative_revision
        self._classification = data_classification
        self._max_output = max_output_tokens
        self._reviewer = reviewer
        self._cost_limit = request_cost_limit
        self._calls = 0
        self.last: ModelCallRecord | None = None

    def bind_reviewer(self, constraints: ReviewerConstraints) -> GovernedModelProvider:
        """Attach trusted independence constraints to this per-invocation provider."""
        self._reviewer = constraints
        return self

    def reviewer_provenance(self, execution_ref: str):
        """Trusted provenance of the deployment that answered the last reviewer call."""
        from ai_dlc.application.review import ModelProvenance

        if self.last is None or self.last.deployment_id is None:
            return None
        registered = self._registry.get(self.last.deployment_id)
        return ModelProvenance.from_registry(
            registered, role=ModelRole.INDEPENDENT_REVIEWER, execution_ref=execution_ref
        )

    async def invoke_model(
        self, role: str, request: Invocation, *, context: AgentContext
    ) -> ExecutionResult:
        model_role = ModelRole(role)
        reviewer = self._reviewer if model_role is ModelRole.INDEPENDENT_REVIEWER else None
        if model_role is ModelRole.INDEPENDENT_REVIEWER and reviewer is None:
            return self._failure(context, "independence_unverifiable")
        self._calls += 1
        prompt = str(request.input.get("prompt", ""))
        selection = ModelSelectionRequest(
            role=model_role,
            data_classification=self._classification,
            requested_output_tokens=self._max_output,
        )
        governed = await self._client.invoke(
            selection,
            request,
            context=context,
            profile=self._profile,
            initiative_revision=self._revision,
            estimated_input_tokens=max(1, len(prompt) // 3),
            max_output_tokens=self._max_output,
            invocation_ref=f"{context.request_id}:{role}:{self._calls}",
            reviewer=reviewer,
            request_cost_limit=self._cost_limit,
        )
        outcome = governed.outcome
        if outcome is GovernedOutcome.SUCCEEDED and governed.result is not None:
            deployment = governed.attempts[-1].deployment_id if governed.attempts else None
            self.last = ModelCallRecord(role, deployment)
            return governed.result
        if outcome is GovernedOutcome.NO_ELIGIBLE_DEPLOYMENT:
            code = (
                "independence_unverifiable"
                if model_role is ModelRole.INDEPENDENT_REVIEWER
                else "model_unavailable"
            )
            return self._failure(context, code)
        if outcome is GovernedOutcome.APPROVAL_REQUIRED:
            return self._failure(context, "approval_required")
        if outcome is GovernedOutcome.BLOCKED:
            status = governed.admission.status.value if governed.admission else ""
            code = "model_quota_blocked" if "quota" in status else "model_budget_blocked"
            return self._failure(context, code)
        if governed.result is not None and governed.result.error is not None:
            return governed.result
        return self._failure(context, "provider_unavailable", retryable=True)

    @staticmethod
    def _failure(context: AgentContext, code: str, *, retryable: bool = False) -> ExecutionResult:
        return ExecutionResult(
            status=ExecutionStatus.FAILED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            error=ExecutionError(code=code, message=code.replace("_", " "), retryable=retryable),
        )
