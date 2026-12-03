"""Change Impact: what a proposed change touches, with the basis for each conclusion."""

from typing import Any

from ai_dlc.domain.identity import Capability

from .base import CapabilityAgent
from .contracts import DIMENSIONS
from .tools import READ_ONLY_ENTERPRISE


class ChangeImpactAgent(CapabilityAgent):
    capability = Capability.CHANGE_IMPACT
    system_prompt = (
        "You assess the impact of a proposed change on a software system for one initiative. "
        "Use the initiative's own architecture and design knowledge, issue history and repository "
        "metadata that you are offered. Consider these dimensions: business process, application, "
        "API, data, upstream dependencies, downstream consumers, operational and documentation. "
        "For EVERY dimension state in `coverage` whether you assessed it or not (and why not). "
        "Report an impact only for an assessed dimension and label its basis: `supported` means "
        "evidence you cite shows it; `inferred` means you reasoned from cited evidence; `unknown` "
        "means you have no basis, and you must say so rather than guess. List missing context "
        "that would change the answer. Never invent flows, systems, interfaces or citations."
    )
    tool_names = (*READ_ONLY_ENTERPRISE, "knowledge_search")

    def partial_fields(self) -> dict[str, Any]:
        return {
            "impacts": [],
            "coverage": [
                {
                    "dimension": dimension,
                    "status": "not_assessed",
                    "reason": "The run stopped before this dimension was assessed.",
                }
                for dimension in DIMENSIONS
            ],
            "missing_context": [],
        }
