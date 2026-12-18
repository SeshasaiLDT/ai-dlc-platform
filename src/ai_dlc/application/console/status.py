"""What this deployment can do, and how its connections are: one read for the Admin portal.

Capabilities are facts of the composition (which workloads and stores were wired), supplied by
whoever composes the console. Nothing here probes a provider or reads a secret; connection
health is what the last validation recorded.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.domain.identity import Principal

from .connections import ConnectionAdmin, Scope

CAPABILITIES = (
    "connection_validation",  # provider connections can be tested
    "knowledge_validation",  # knowledge-store connections can be tested
    "enterprise_gateway",  # agents can call Jira, ServiceNow and Git tools
    "workspace_git",  # agents can clone bound repositories into a workspace
    "durable_approvals",  # approvals are enforced across workloads
    "model_inventory",  # Bedrock's available models can be listed
)
TARGETS = ("Jira", "ServiceNow", "RemoteGit")


@dataclass(frozen=True, slots=True)
class DeploymentFacts:
    configuration_store: Literal["seed", "dynamodb"] = "seed"
    #: capability id -> None when available, else a short reason code.
    unavailable: dict[str, str] = field(default_factory=dict)
    gateway_targets: frozenset[str] = frozenset()


class CapabilityView(ContractModel):
    id: str
    available: bool
    detail_code: str | None = None


class TargetStatus(ContractModel):
    name: str
    configured: bool


class ConnectionCounts(ContractModel):
    total: int = 0
    enabled: int = 0
    disabled: int = 0
    healthy: int = 0
    unhealthy: int = 0
    unknown: int = 0
    validation_required: int = 0


class PlatformStatus(ContractModel):
    configuration_store: str
    capabilities: tuple[CapabilityView, ...]
    gateway_targets: tuple[TargetStatus, ...]
    connections: ConnectionCounts


class PlatformStatusService:
    def __init__(self, connections: ConnectionAdmin, facts: DeploymentFacts) -> None:
        self._connections, self._facts = connections, facts

    def get(self, request: Scope, principal: Principal) -> PlatformStatus:
        # Authorizes exactly as the connection list does, and counts only what it returns.
        items = self._connections.list(request, principal).items
        facts = self._facts
        return PlatformStatus(
            configuration_store=facts.configuration_store,
            capabilities=tuple(
                CapabilityView(
                    id=name,
                    available=name not in facts.unavailable,
                    detail_code=facts.unavailable.get(name),
                )
                for name in CAPABILITIES
            ),
            gateway_targets=tuple(
                TargetStatus(name=name, configured=name in facts.gateway_targets)
                for name in TARGETS
            ),
            connections=ConnectionCounts(
                total=len(items),
                enabled=sum(item.status == "enabled" for item in items),
                disabled=sum(item.status == "disabled" for item in items),
                healthy=sum(item.health == "healthy" for item in items),
                unhealthy=sum(item.health == "unhealthy" for item in items),
                unknown=sum(item.health == "unknown" for item in items),
                validation_required=sum(item.validation_required for item in items),
            ),
        )
