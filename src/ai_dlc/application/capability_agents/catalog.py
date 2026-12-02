"""One table describing each capability contract, and the manifest built from it.

Agents are registered through the existing agent registry with these manifests. The
orchestrator discovers them by capability name; it holds no catalog of its own to edit.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from pydantic import JsonValue

from ai_dlc.application.agent_harness import ModelRole
from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.agent_registry import AgentManifest
from ai_dlc.domain.identity import Capability

from .contracts import (
    CONTRACT_VERSION,
    ChangeImpactInput,
    ChangeImpactOutput,
    CodeAnalysisInput,
    CodeAnalysisOutput,
    ImplementationInput,
    ImplementationOutput,
    InvestigationInput,
    InvestigationOutput,
    VerificationInput,
    VerificationOutput,
)


@dataclass(frozen=True, slots=True)
class CapabilityContract:
    capability: Capability
    agent_id: str
    description: str
    input_model: type[ContractModel]
    output_model: type[ContractModel]
    model_role: ModelRole
    # Manifest permission labels *request* access; the platform still grants or denies each use.
    permissions: frozenset[str]

    @property
    def schema_id(self) -> str:
        return f"capability.{self.capability.value}.v{CONTRACT_VERSION.split('.')[0]}"


def _contract(capability, description, inputs, outputs, role, permissions=()):
    return CapabilityContract(
        capability,
        f"{capability.value.replace('_', '-')}-agent",
        description,
        inputs,
        outputs,
        role,
        frozenset(permissions),
    )


CONTRACTS: Mapping[Capability, CapabilityContract] = MappingProxyType(
    {
        item.capability: item
        for item in (
            _contract(
                Capability.INVESTIGATION,
                "Evidence-based, environment-aware investigation of an incident or question.",
                InvestigationInput,
                InvestigationOutput,
                ModelRole.STANDARD_REASONING,
            ),
            _contract(
                Capability.CHANGE_IMPACT,
                "Assesses the business, application, API, data and operational impact of a change.",
                ChangeImpactInput,
                ChangeImpactOutput,
                ModelRole.DEEP_REASONING,
            ),
            _contract(
                Capability.CODE_ANALYSIS,
                "Read-only analysis of affected repositories, files, dependencies and risks.",
                CodeAnalysisInput,
                CodeAnalysisOutput,
                ModelRole.STANDARD_REASONING,
                ("git.read",),
            ),
            _contract(
                Capability.IMPLEMENTATION,
                "Governed code, test, configuration and documentation changes in a task workspace.",
                ImplementationInput,
                ImplementationOutput,
                ModelRole.DEEP_REASONING,
                ("git.read", "git.write"),
            ),
            _contract(
                Capability.VERIFICATION,
                "Independent, read-only verification of a change against criteria and rules.",
                VerificationInput,
                VerificationOutput,
                ModelRole.INDEPENDENT_REVIEWER,
                ("artifact.read",),
            ),
        )
    }
)


def input_schema(capability: Capability) -> dict[str, JsonValue]:
    return CONTRACTS[capability].input_model.model_json_schema()


def output_schema(capability: Capability) -> dict[str, JsonValue]:
    return CONTRACTS[capability].output_model.model_json_schema(mode="serialization")


def capability_manifest(
    capability: Capability, *, endpoint: str, agent_version: str = "1.0.0", health=None
) -> AgentManifest:
    """Registry manifest for one capability agent. Carries no secret or physical resource."""
    contract = CONTRACTS[capability]
    fields = {"health": health} if health is not None else {}
    return AgentManifest(
        agent_id=contract.agent_id,
        name=contract.agent_id.replace("-", " ").title(),
        description=contract.description,
        agent_version=agent_version,
        a2a_endpoint=endpoint,
        capabilities=(capability.value,),
        input_schema=input_schema(capability),
        output_schema=output_schema(capability),
        permissions=contract.permissions,
        **fields,
    )
