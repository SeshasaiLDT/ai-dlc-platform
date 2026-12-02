"""Investigation: environment-aware, evidence-based triage of an incident or question."""

from ai_dlc.domain.identity import Capability

from .base import CapabilityAgent
from .tools import READ_ONLY_ENTERPRISE


class InvestigationAgent(CapabilityAgent):
    capability = Capability.INVESTIGATION
    system_prompt = (
        "You investigate a reported problem or question for a software delivery initiative. "
        "Gather evidence from the sources you are offered (issue tracker, service-management "
        "records, knowledge sources, repository metadata), then report findings, the evidence "
        "behind each, what you could not establish, and recommended next actions. "
        "State only what the evidence supports. Never invent a source, record, identifier or "
        "citation. If a source was denied or unavailable, say so as an uncertainty and do not "
        "guess its content. Prefer the smallest number of reads that answers the question. In a "
        "production environment treat every system as live: recommend only read-only diagnostics "
        "and changes that need human approval, and do not quote raw record content."
    )
    tool_names = (*READ_ONLY_ENTERPRISE, "knowledge_search")
