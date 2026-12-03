"""AIDLC-79: Auto routing through the existing router, classifier fallback and agent registry."""

import asyncio
from datetime import UTC, datetime

import pytest
from support.console import ALPHA, BETA, OWNER, STRANGER, VIEWER, ConsoleWorld
from test_classifier_fallback import FakeModel, reply

from ai_dlc.adapters.agent_registry.in_memory import InMemoryAgentRegistryRepository
from ai_dlc.application.agent_registry import AgentRegistry
from ai_dlc.application.capability_agents.catalog import capability_manifest
from ai_dlc.application.console.errors import ConsoleError
from ai_dlc.application.console.routing import RouteRequest
from ai_dlc.application.routing import ClassifierFallback, DeterministicRouter
from ai_dlc.composition.console import build_console_services
from ai_dlc.domain.identity import Capability
from ai_dlc.domain.initiative import InitiativeProfile


def routing_world(*, register=True, model=None, workflows=True, classifier=True):
    world = ConsoleWorld()
    document = world.initiatives.get(ALPHA).profile.model_dump(mode="json")
    document["routing"] = {
        "capabilities": [{"capability": c.value} for c in Capability],
        "workflows": [{"id": "triage", "capability": "investigation"}] if workflows else [],
        "classifier": {"enabled": classifier},
    }
    world.initiatives.update(ALPHA, InitiativeProfile.model_validate(document))
    repository = InMemoryAgentRegistryRepository()
    registry = AgentRegistry(repository)
    if register:
        for capability in Capability:
            registry.register(
                capability_manifest(
                    capability,
                    endpoint=f"https://{capability.value.replace('_', '-')}.invalid/a2a",
                    health={"status": "healthy", "checked_at": datetime.now(UTC)},
                )
            )
    router = DeterministicRouter(world.authorization)
    world.model = model or FakeModel(reply())
    world.services = build_console_services(
        contexts=world.contexts,
        authorization=world.authorization,
        initiatives=world.initiatives,
        memberships=world.memberships,
        router=router,
        agent_registry=registry,
        classifier=ClassifierFallback(router, world.model),
    )
    return world


def route(world, caller=OWNER, **fields):
    request = RouteRequest(
        initiative_id=fields.pop("initiative_id", ALPHA),
        content=fields.pop("content", "the booking page is slow after the release"),
        **fields,
    )
    return asyncio.run(world.services.routing.resolve(request, caller))


def test_a_configured_workflow_routes_deterministically_without_a_model():
    world = routing_world()
    result = route(world, workflow_ids=("triage",))
    assert (result.outcome, result.capability, result.workflow_id) == (
        "routed",
        "investigation",
        "triage",
    )
    assert result.source == "deterministic" and result.invocation_input["objective"]
    assert world.model.calls == []


def test_free_text_uses_the_classifier_only_when_deterministic_routing_cannot_decide():
    world = routing_world()
    result = route(world)
    assert (result.outcome, result.capability, result.source) == (
        "routed",
        "investigation",
        "classifier",
    )
    assert result.rule == "model_suggested" and len(world.model.calls) == 1


def test_insufficient_information_is_reported_not_guessed():
    world = routing_world(model=FakeModel(reply(capability="implementation")))
    result = route(world)
    assert result.outcome == "needs_input" and result.capability == "implementation"
    assert result.missing_inputs == ("repository_id",)
    supplied = route(world, known_inputs={"repository_id": "repo-one"})
    assert supplied.outcome == "routed" and supplied.invocation_input["repository_id"] == "repo-one"


def test_unresolved_unavailable_and_denied_outcomes():
    unresolved = route(routing_world(classifier=False))
    assert unresolved.outcome == "unresolved" and unresolved.reason == "classifier_disabled"
    assert route(routing_world(register=False), workflow_ids=("triage",)).outcome == "unavailable"
    low = routing_world(model=FakeModel(reply(confidence=0.1)))
    assert route(low).outcome == "unresolved"
    unknown = route(routing_world(), workflow_ids=("no-such",))
    assert unknown.outcome in {
        "unresolved",
        "routed",
    }  # unknown workflows may fall to the classifier


def test_authorization_and_initiative_isolation():
    world = routing_world()
    request = RouteRequest(initiative_id=ALPHA, content="anything", workflow_ids=("triage",))
    for caller in (STRANGER,):
        with pytest.raises(ConsoleError) as caught:
            asyncio.run(world.services.routing.resolve(request, caller))
        assert caught.value.code == "authorization_failed"
    other = RouteRequest(initiative_id=BETA, content="anything")
    with pytest.raises(ConsoleError):
        asyncio.run(world.services.routing.resolve(other, OWNER))
    # A viewer holds no capability grant, so no capability can be routed for them.
    assert route(world, VIEWER, workflow_ids=("triage",)).outcome == "denied"
