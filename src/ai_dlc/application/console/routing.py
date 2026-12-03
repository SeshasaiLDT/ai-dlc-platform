"""Auto routing for a free-text request (AIDLC-79).

Uses the existing deterministic router and, only where it allows it, the existing classifier
fallback. It decides *which capability or workflow*; it neither plans a graph nor runs anything.
The caller then submits the proposed single-step plan through the existing ``task.submit_plan``
and ``task.start`` path, so acceptance, authorization and execution stay where they are.

An explicit action never reaches this service: the UI keeps deterministic routing for it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from ai_dlc.application.agent_harness import create_agent_context
from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.capability_agents.catalog import CONTRACTS
from ai_dlc.application.planning.models import Identifier
from ai_dlc.application.routing import (
    ClassificationOutcome,
    RoutingOutcome,
    RoutingRequest,
)
from ai_dlc.domain.identity import Principal

from .access import AccessService

Outcome = Literal["routed", "needs_input", "unresolved", "denied", "unavailable", "invalid"]


class RouteRequest(ContractModel):
    initiative_id: Identifier
    content: str = Field(min_length=1, max_length=4000)
    workflow_ids: tuple[Identifier, ...] = Field(default=(), max_length=8)
    # Values the caller already has (for example ``repository_id``); they never affect routing.
    known_inputs: dict[str, str] = Field(default_factory=dict, max_length=16)


class RouteResult(ContractModel):
    outcome: Outcome
    reason: str
    rule: str
    source: Literal["deterministic", "classifier"]
    initiative_revision: int
    capability: str | None = None
    workflow_id: str | None = None
    # The inputs the UI should submit for the capability, and the required ones still missing.
    invocation_input: dict[str, str] | None = None
    missing_inputs: tuple[str, ...] = ()


class RouteService:
    def __init__(self, access: AccessService, router, registry, classifier=None):
        self._access, self._router = access, router
        self._registry, self._classifier = registry, classifier

    async def resolve(self, request: RouteRequest, principal: Principal) -> RouteResult:
        trusted = self._access.trusted(principal, request.initiative_id)
        resolution = trusted.resolution
        context = create_agent_context(
            task_id=f"route-{trusted.resolution.correlation_id}"[:96],
            authorization=resolution.authorization,
            correlation_id=resolution.correlation_id,
        )
        profile, revision = resolution.profile, trusted.initiative_revision
        routing = RoutingRequest(workflow_ids=request.workflow_ids, content=request.content)
        decision = self._router.route(
            routing, context=context, profile=profile, initiative_revision=revision
        )
        source = "deterministic"
        if decision.classifier_candidate and self._classifier is not None:
            classified = await self._classifier.classify(
                routing,
                decision=decision,
                context=context,
                profile=profile,
                initiative_revision=revision,
            )
            source = "classifier"
            if classified.outcome is ClassificationOutcome.CLASSIFIED and classified.routing:
                decision = classified.routing
            else:
                return RouteResult(
                    outcome="denied"
                    if classified.outcome is ClassificationOutcome.DENIED
                    else "unresolved",
                    reason=classified.reason.value,
                    rule="none",
                    source="classifier",
                    initiative_revision=revision,
                )
        if decision.outcome is not RoutingOutcome.ROUTED:
            mapped = {
                RoutingOutcome.DENIED: "denied",
                RoutingOutcome.UNRESOLVED: "unresolved",
                RoutingOutcome.INVALID_REQUEST: "invalid",
                RoutingOutcome.CONFIGURATION_ERROR: "unavailable",
            }[decision.outcome]
            return RouteResult(
                outcome=mapped,
                reason=decision.reason.value,
                rule=decision.rule.value,
                source=source,
                initiative_revision=revision,
            )
        capability = decision.capability
        base = {
            "reason": decision.reason.value,
            "rule": decision.rule.value,
            "source": source,
            "initiative_revision": revision,
            "capability": capability.value,
            "workflow_id": decision.workflow_id,
        }
        allowed = frozenset(p.value for p in resolution.authorization.tool_permissions)
        if not self._registry.discover(
            required_capabilities=frozenset({capability.value}), allowed_permissions=allowed
        ):
            return RouteResult(outcome="unavailable", **base)
        schema = CONTRACTS[capability].input_model.model_json_schema()
        supplied = {"objective": request.content, **request.known_inputs}
        fields = set(schema.get("properties", {}))
        invocation = {key: value for key, value in supplied.items() if key in fields}
        missing = tuple(sorted(set(schema.get("required", [])) - set(invocation)))
        return RouteResult(
            outcome="needs_input" if missing else "routed",
            invocation_input=invocation,
            missing_inputs=missing,
            **base,
        )
