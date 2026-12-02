"""Trusted, per-initiative capability-agent configuration.

Deployment-owned. Nothing here comes from a request. A request may only *tighten* the limits
(see ``limits.resolve_limits``). Production versus non-production behaviour is configuration, not
code: an initiative declares its environment class and the agents adapt.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Protocol

import yaml
from pydantic import Field, field_validator, model_validator

from ai_dlc.application.agent_harness import DataClassification, ModelRole
from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.domain.identity import Capability

from .contracts import EnvironmentClass


class IterationLimits(ContractModel):
    """Finite by construction: every field has a hard ceiling no configuration can exceed."""

    max_reasoning_steps: int = Field(default=8, ge=1, le=50)
    max_tool_calls: int = Field(default=12, ge=0, le=100)
    # The structured-output validator caps regeneration at three attempts.
    max_repair_attempts: int = Field(default=2, ge=0, le=3)
    max_review_rounds: int = Field(default=2, ge=0, le=10)
    # Identical (tool, arguments) requests tolerated before the loop is declared self-referential.
    max_repeated_calls: int = Field(default=1, ge=0, le=3)


class CapabilityPolicy(ContractModel):
    limits: IterationLimits = IterationLimits()
    model_role: ModelRole | None = None  # None: the capability's default role
    # Tools the trusted deployment permits, intersected with the capability's own catalog and
    # with what authorization/tool policy discovery offers. None: the capability's full catalog.
    allowed_tools: frozenset[str] | None = None
    # Implementation only: refuse to start unless the design artifact is approved.
    require_approved_design: bool = False


class InitiativeCapabilitySettings(ContractModel):
    initiative_id: str
    environment_class: EnvironmentClass
    data_classification: DataClassification = DataClassification.INTERNAL
    # Production keeps raw source content out of results; non-production keeps bounded excerpts.
    excerpts: Literal["none", "bounded"] | None = None
    capabilities: dict[Capability, CapabilityPolicy] = Field(default_factory=dict)
    # Per-capability knowledge/repository hints the deployment wants the agents to use first.
    knowledge_query_hint: str | None = Field(default=None, max_length=300)

    @field_validator("initiative_id")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("initiative_id must be nonblank")
        return value

    @model_validator(mode="after")
    def default_excerpts(self) -> InitiativeCapabilitySettings:
        if self.excerpts is None:
            object.__setattr__(
                self, "excerpts", "none" if self.environment_class == "production" else "bounded"
            )
        return self

    def policy(self, capability: Capability) -> CapabilityPolicy:
        return self.capabilities.get(capability, CapabilityPolicy())


class CapabilitySettingsProvider(Protocol):
    def get(self, initiative_id: str) -> InitiativeCapabilitySettings | None: ...


class StaticCapabilitySettings:
    """Settings held in memory. Production loads them from deployment configuration."""

    def __init__(self, settings: Mapping[str, InitiativeCapabilitySettings] | tuple = ()) -> None:
        items = settings.values() if isinstance(settings, Mapping) else settings
        self._by_initiative = {item.initiative_id: item for item in items}

    def get(self, initiative_id: str) -> InitiativeCapabilitySettings | None:
        return self._by_initiative.get(initiative_id)


def load_capability_settings(path: Path) -> InitiativeCapabilitySettings:
    """Strict YAML loader: unknown keys fail the load rather than being ignored."""
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError("capability settings must be a mapping")
    return InitiativeCapabilitySettings.model_validate(data)
