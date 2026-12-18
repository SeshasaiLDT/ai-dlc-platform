"""Model configuration for the console: registered deployments and what the provider offers.

Every change goes through ``ModelRegistryAdmin``, which authorizes a platform administrator and
commits the record together with its own audit event; nothing here writes the registry
directly. Initiative administrators may read the registry, because their budgets and escalation
policy refer to its roles. Budgets, quotas, escalation and review policy are sections of the
Initiative Profile and change through ``initiative.validate`` / ``initiative.activate``; this
module adds no second place to configure them.

The provider inventory (for example Amazon Bedrock) is optional and read-only. It answers
"what could be registered"; it never registers, enables or prices anything.
"""

from __future__ import annotations

from typing import Protocol
from uuid import uuid4

from pydantic import Field

from ai_dlc.application.agent_harness import (
    DataClassification,
    DeploymentType,
    InputModality,
    LatencyPreference,
    ModelRole,
    ResponseCapability,
)
from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.audit.models import Actor
from ai_dlc.application.authorization import AuthorizationDeniedError
from ai_dlc.application.model_registry.errors import (
    DeploymentExistsError,
    DeploymentNotFoundError,
    ModelRegistryError,
    RevisionConflictError,
)
from ai_dlc.application.model_registry.models import ModelDeploymentSpec, RegisteredModel
from ai_dlc.domain.identity import Principal

from .connections import Scope
from .errors import ConsoleError


class AvailableModel(ContractModel):
    model_identifier: str = Field(min_length=1, max_length=128)
    name: str = Field(max_length=200)
    provider: str = Field(max_length=80)
    kind: str = Field(pattern=r"^(foundation_model|inference_profile)$")
    region: str = Field(max_length=64)
    input_modalities: tuple[str, ...] = ()
    active: bool = True


class ModelInventory(Protocol):
    def list_available(self) -> tuple[AvailableModel, ...]:
        """What the provider account offers in this region. Raise on any failure."""


class RegisterModel(ContractModel):
    spec: ModelDeploymentSpec


class UpdateModel(RegisterModel):
    expected_revision: int = Field(ge=1, strict=True)


class SetModelEnabled(ContractModel):
    deployment_id: str = Field(min_length=1, max_length=80)
    enabled: bool
    expected_revision: int = Field(ge=1, strict=True)


class NoRequest(ContractModel):
    pass


class ModelView(ContractModel):
    spec: ModelDeploymentSpec
    enabled: bool
    availability: str
    revision: int
    updated_at: str
    audit_recorded: bool | None = None


class ModelOptions(ContractModel):
    deployment_types: tuple[str, ...]
    classifications: tuple[str, ...]
    roles: tuple[str, ...]
    input_modalities: tuple[str, ...]
    response_capabilities: tuple[str, ...]
    performance_classes: tuple[str, ...]


class ModelList(ContractModel):
    items: tuple[ModelView, ...]
    options: ModelOptions


class AvailableModelList(ContractModel):
    # False: no inventory is configured for this deployment; identifiers are typed by hand.
    available: bool
    items: tuple[AvailableModel, ...]


def _values(enum) -> tuple[str, ...]:
    return tuple(str(item.value) for item in enum)


OPTIONS = ModelOptions(
    deployment_types=_values(DeploymentType),
    classifications=_values(DataClassification),
    roles=_values(ModelRole),
    input_modalities=_values(InputModality),
    response_capabilities=_values(ResponseCapability),
    performance_classes=_values(LatencyPreference),
)


def model_view(record: RegisteredModel, *, audit_recorded: bool | None = None) -> ModelView:
    return ModelView(
        spec=record.spec,
        enabled=record.enabled,
        availability=record.availability.value,
        revision=record.revision,
        updated_at=record.updated_at.isoformat().replace("+00:00", "Z"),
        audit_recorded=audit_recorded,
    )


class ModelConsole:
    def __init__(self, connections, admin, reader, inventory: ModelInventory | None, audit=None):
        # ``connections`` is the ConnectionAdmin: one definition of who is an administrator.
        self._callers, self._admin, self._reader = connections, admin, reader
        self._inventory, self._audit = inventory, audit

    def list(self, request: Scope, principal: Principal) -> ModelList:
        self._callers.authorize(principal, request.initiative_id)
        try:
            records = self._reader.list()
        except Exception:
            raise ConsoleError("model_storage_failed") from None
        return ModelList(items=tuple(model_view(item) for item in records), options=OPTIONS)

    def available(self, request: NoRequest, principal: Principal) -> AvailableModelList:
        self._callers.authorize(principal, None, platform_only=True)
        if self._inventory is None:
            return AvailableModelList(available=False, items=())
        try:
            items = self._inventory.list_available()
        except Exception:
            raise ConsoleError("model_inventory_unavailable") from None
        return AvailableModelList(
            available=True,
            items=tuple(sorted(items, key=lambda item: (item.provider, item.model_identifier))),
        )

    def _apply(self, principal, deployment_id: str, action: str, details: dict, call):
        self._callers.authorize(principal, None, platform_only=True)
        correlation_id = uuid4().hex
        try:
            before = self._reader.list()
            record = call(correlation_id)
        except AuthorizationDeniedError:
            raise ConsoleError("authorization_failed") from None
        except DeploymentExistsError:
            raise ConsoleError("model_exists") from None
        except DeploymentNotFoundError:
            raise ConsoleError("model_not_found") from None
        except RevisionConflictError:
            raise ConsoleError("stale_model") from None
        except ModelRegistryError:
            raise ConsoleError("model_storage_failed") from None
        except (ValueError, TypeError):
            raise ConsoleError("invalid_model") from None
        changed = record not in before
        recorded = None
        if changed:
            # The registry's own audit event committed with the record. This one puts the
            # change on the platform trail the console reads.
            recorded = self._audit is not None and self._audit.try_record(
                self._audit.event(
                    actor=Actor.user(principal),
                    action=action,
                    target_type="model_deployment",
                    target_id=deployment_id,
                    initiative_id=None,
                    result="success",
                    correlation_id=correlation_id,
                    details={**details, "revision": record.revision},
                )
            )
        return model_view(record, audit_recorded=recorded)

    def register(self, request: RegisterModel, principal: Principal) -> ModelView:
        spec = request.spec
        return self._apply(
            principal,
            spec.deployment_id,
            "model.deployment_registered",
            {"roles": sorted(role.value for role in spec.governance.eligible_roles)},
            lambda correlation_id: self._admin.register(
                principal, spec, correlation_id=correlation_id
            ),
        )

    def update(self, request: UpdateModel, principal: Principal) -> ModelView:
        spec = request.spec
        return self._apply(
            principal,
            spec.deployment_id,
            "model.deployment_updated",
            {"roles": sorted(role.value for role in spec.governance.eligible_roles)},
            lambda correlation_id: self._admin.update_metadata(
                principal,
                spec,
                expected_revision=request.expected_revision,
                correlation_id=correlation_id,
            ),
        )

    def set_enabled(self, request: SetModelEnabled, principal: Principal) -> ModelView:
        method = self._admin.enable if request.enabled else self._admin.disable
        return self._apply(
            principal,
            request.deployment_id,
            "model.deployment_enabled" if request.enabled else "model.deployment_disabled",
            {},
            lambda correlation_id: method(
                principal,
                request.deployment_id,
                expected_revision=request.expected_revision,
                correlation_id=correlation_id,
            ),
        )
