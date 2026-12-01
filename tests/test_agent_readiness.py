"""AIDLC-58 readiness, compatibility and fail-closed dispatch."""

from datetime import timedelta

import pytest
from pydantic import ValidationError
from test_agent_registry import NOW, manifest, registry
from test_orchestrator import execute, register, world

from ai_dlc.application.agent_registry import AgentHealth, ReadinessPolicy

ALLOWED = frozenset({"documents.read"})


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"health": AgentHealth()}, "health_not_ready"),
        ({"health": AgentHealth(status="healthy")}, "health_unobserved"),
        ({"health": AgentHealth(status="unhealthy", checked_at=NOW)}, "health_not_ready"),
        (
            {"health": AgentHealth(status="healthy", checked_at=NOW - timedelta(seconds=301))},
            "health_stale",
        ),
        (
            {"health": AgentHealth(status="healthy", checked_at=NOW + timedelta(seconds=1))},
            "health_future",
        ),
        ({"manifest_version": "2.0.0"}, "manifest_version_incompatible"),
        ({"a2a_protocol_version": "2.0"}, "a2a_version_incompatible"),
        ({"a2a_protocol_binding": "GRPC"}, "a2a_version_incompatible"),
    ],
)
def test_readiness_is_queryable_and_excludes_unusable_agents(changes, reason):
    agents = registry()
    agents.register(manifest(**changes))
    health = agents.health("reviewer", allowed_permissions=ALLOWED)
    assert not health.eligible and reason in health.reasons
    assert not agents.discover(allowed_permissions=ALLOWED)
    assert agents.health("reviewer") is None
    assert agents.health("missing", allowed_permissions=ALLOWED) is None


def test_capability_and_agent_version_compatibility():
    agents = registry()
    agents.policy = ReadinessPolicy(required_agent_majors={"document.review": 2})
    agents.register(manifest())
    required = frozenset({"document.review"})
    assert not agents.discover(required_capabilities=required, allowed_permissions=ALLOWED)
    assert (
        "agent_version_incompatible"
        in agents.health(
            "reviewer", allowed_permissions=ALLOWED, required_capabilities=required
        ).reasons
    )
    agents.register(manifest(agent_version="2.3.4", manifest_version="1.9.1"))
    assert agents.discover(required_capabilities=required, allowed_permissions=ALLOWED)
    assert not agents.discover(
        required_capabilities=frozenset({"missing"}), allowed_permissions=ALLOWED
    )


def test_health_observation_updates_revision_and_recovers_readiness():
    agents = registry()
    original = agents.register(manifest(health=AgentHealth()))
    observed = agents.observe_health(
        "reviewer",
        AgentHealth(status="healthy", checked_at=NOW, message="private diagnostic"),
        expected_revision=original.revision,
    )
    assert observed.revision == 2
    assert agents.health("reviewer", allowed_permissions=ALLOWED).eligible
    assert agents.health("reviewer", allowed_permissions=ALLOWED).health.message is None
    with pytest.raises(ValueError, match="revision conflict"):
        agents.observe_health(
            "reviewer", AgentHealth(status="unhealthy", checked_at=NOW), expected_revision=1
        )
    assert agents.get("reviewer") == observed
    with pytest.raises(ValueError):
        agents.observe_health(
            "reviewer",
            AgentHealth(status="healthy", checked_at=NOW - timedelta(seconds=1)),
            expected_revision=2,
        )
    with pytest.raises(ValueError):
        agents.observe_health(
            "reviewer",
            AgentHealth(status="healthy", checked_at=NOW + timedelta(seconds=1)),
            expected_revision=2,
        )
    with pytest.raises(ValidationError):
        AgentHealth(status="healthy", checked_at=NOW.replace(tzinfo=None))


def test_degraded_and_diagnostic_health_policy():
    agents = registry()
    agents.register(manifest(health=AgentHealth(status="degraded", checked_at=NOW)))
    assert agents.discover(allowed_permissions=ALLOWED)
    agents.policy = ReadinessPolicy(allow_degraded=False)
    assert not agents.discover(allowed_permissions=ALLOWED)
    assert agents.discover(allowed_permissions=ALLOWED, include_unhealthy=True)
    agents.register(manifest(manifest_version="2.0.0"))
    assert not agents.discover(allowed_permissions=ALLOWED, include_unhealthy=True)


def test_incompatible_or_unavailable_agent_never_falls_back_to_unauthorized_substitute():
    service, agents, calls = world()
    register(agents)
    original = agents.get("new-agent").manifest
    agents.register(original.model_copy(update={"manifest_version": "2.0.0"}))
    register(agents, "unauthorized", permissions=frozenset({"jira.write"}))
    assert execute(service).error.code == "agent_not_found"
    assert not calls


def test_dispatch_defends_against_unfiltered_reader_and_later_health_failure():
    service, agents, calls = world()
    register(agents)
    original = agents.get("new-agent")
    agents.register(original.manifest.model_copy(update={"a2a_protocol_version": "9.0"}))
    from types import SimpleNamespace

    service.registry = SimpleNamespace(discover=lambda **_: (agents.get("new-agent"),))
    assert execute(service).error.code == "agent_not_found"
    assert not calls
