"""Model configuration through the console: who may change the registry, and what is shown."""

import pytest
from support.console import ADMIN, ALPHA, OWNER, ROOT, ConsoleWorld
from test_console_connections import code, durable
from test_model_registry import spec

from ai_dlc.adapters.model_registry.bedrock_inventory import BedrockModelInventory
from ai_dlc.application.agent_harness import ModelRole
from ai_dlc.application.console import connections as c
from ai_dlc.application.console import models as m
from ai_dlc.application.model_registry.models import DeploymentGovernance

HAIKU = spec(
    "haiku-primary",
    model_family="claude-haiku",
    governance=DeploymentGovernance(
        supported_classifications=spec().governance.supported_classifications,
        eligible_roles=frozenset({ModelRole.ROUTING}),
    ),
)


@pytest.fixture(params=["memory", "dynamodb"])
def world(request):
    return ConsoleWorld(connection_stores=durable if request.param == "dynamodb" else None)


def test_a_platform_administrator_registers_and_enables_a_deployment(world):
    models = world.services.models
    registered = models.register(m.RegisterModel(spec=HAIKU), ROOT)
    # New deployments start disabled: enabling is its own audited step.
    assert (registered.enabled, registered.revision, registered.audit_recorded) == (False, 1, True)
    enabled = models.set_enabled(
        m.SetModelEnabled(deployment_id="haiku-primary", enabled=True, expected_revision=1), ROOT
    )
    assert (enabled.enabled, enabled.revision) == (True, 2)
    listing = models.list(c.Scope(), ROOT)
    assert [item.spec.deployment_id for item in listing.items] == ["haiku-primary"]
    assert listing.items[0].spec.governance.eligible_roles == frozenset({ModelRole.ROUTING})
    assert set(listing.options.roles) == {
        "routing",
        "standard_reasoning",
        "deep_reasoning",
        "independent_reviewer",
    }
    actions = [a for a, _ in world.audit_actions("model_deployment", "haiku-primary", None)]
    assert set(actions) == {"model.deployment_registered", "model.deployment_enabled"}
    # The registry's own audit log committed with each record.
    assert [e.operation.value for e in world.parts.model_repository.audit_events()] == [
        "register",
        "enable",
    ]


def test_registry_changes_are_conditional_and_refused_to_everyone_else(world):
    models = world.services.models
    for principal in (ADMIN, OWNER):
        assert code(lambda p=principal: models.register(m.RegisterModel(spec=HAIKU), p)) == (
            "authorization_failed"
        )
    assert world.parts.model_reader.list() == ()
    models.register(m.RegisterModel(spec=HAIKU), ROOT)
    assert code(lambda: models.register(m.RegisterModel(spec=HAIKU), ROOT)) == "model_exists"
    wider = HAIKU.model_copy(
        update={
            "governance": DeploymentGovernance(
                supported_classifications=HAIKU.governance.supported_classifications,
                eligible_roles=frozenset({ModelRole.ROUTING, ModelRole.STANDARD_REASONING}),
            )
        }
    )
    updated = models.update(m.UpdateModel(spec=wider, expected_revision=1), ROOT)
    assert updated.revision == 2
    assert code(lambda: models.update(m.UpdateModel(spec=HAIKU, expected_revision=1), ROOT)) == (
        "stale_model"
    )
    assert (
        code(
            lambda: models.set_enabled(
                m.SetModelEnabled(deployment_id="missing", enabled=True, expected_revision=1), ROOT
            )
        )
        == "model_not_found"
    )
    assert (
        code(
            lambda: models.set_enabled(
                m.SetModelEnabled(deployment_id="haiku-primary", enabled=True, expected_revision=2),
                ADMIN,
            )
        )
        == "authorization_failed"
    )


def test_an_initiative_administrator_reads_the_registry_but_not_the_inventory(world):
    models = world.services.models
    models.register(m.RegisterModel(spec=HAIKU), ROOT)
    assert len(models.list(c.Scope(initiative_id=ALPHA), ADMIN).items) == 1
    assert code(lambda: models.list(c.Scope(initiative_id=ALPHA), OWNER)) == "authorization_failed"
    assert code(lambda: models.available(m.NoRequest(), ADMIN)) == "authorization_failed"
    available = models.available(m.NoRequest(), ROOT)
    assert available.available and {i.kind for i in available.items} == {
        "foundation_model",
        "inference_profile",
    }
    world.parts.inventory.fail = True
    assert code(lambda: models.available(m.NoRequest(), ROOT)) == "model_inventory_unavailable"


def test_the_bedrock_inventory_lists_models_and_every_page_of_inference_profiles():
    class Bedrock:
        def __init__(self):
            self.calls = []

        def list_foundation_models(self):
            return {
                "modelSummaries": [
                    {
                        "modelId": "anthropic.claude-haiku-4-5-20251001-v1:0",
                        "modelName": "Claude Haiku 4.5",
                        "providerName": "Anthropic",
                        "inputModalities": ["TEXT", "IMAGE"],
                        "modelLifecycle": {"status": "ACTIVE"},
                    },
                    {"modelId": "legacy.model-v1", "modelLifecycle": {"status": "LEGACY"}},
                    {"modelName": "no identifier"},
                ]
            }

        def list_inference_profiles(self, **kwargs):
            self.calls.append(kwargs)
            if "nextToken" not in kwargs:
                return {
                    "inferenceProfileSummaries": [
                        {
                            "inferenceProfileId": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
                            "inferenceProfileName": "US Claude Sonnet 4.5",
                            "status": "ACTIVE",
                        }
                    ],
                    "nextToken": "page-2",
                }
            return {
                "inferenceProfileSummaries": [
                    {"inferenceProfileId": "us.anthropic.claude-opus-4-5-20251101-v1:0"}
                ]
            }

    client = Bedrock()
    items = BedrockModelInventory(client, region="us-east-1").list_available()
    assert [(i.model_identifier.split(".")[-1][:12], i.kind, i.active) for i in items] == [
        ("claude-haiku", "foundation_model", True),
        ("model-v1", "foundation_model", False),
        ("claude-sonne", "inference_profile", True),
        ("claude-opus-", "inference_profile", False),
    ]
    assert items[2].provider == "anthropic"
    assert client.calls == [{"maxResults": 100}, {"maxResults": 100, "nextToken": "page-2"}]
