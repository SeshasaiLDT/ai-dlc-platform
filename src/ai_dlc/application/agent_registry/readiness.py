"""One readiness/compatibility policy for registry discovery and trusted dispatch."""

from datetime import datetime
from typing import Annotated

from pydantic import Field

from ai_dlc.application.agent_harness.models import ContractModel

from .models import AgentHealth, RegisteredAgent


class ReadinessPolicy(ContractModel):
    max_health_age_seconds: float = Field(default=300, gt=0, le=86400, allow_inf_nan=False)
    allow_degraded: bool = True
    required_agent_majors: dict[str, Annotated[int, Field(ge=0, strict=True)]] = Field(
        default_factory=dict
    )


class AgentReadiness(ContractModel):
    agent_id: str
    revision: int
    health: AgentHealth
    eligible: bool
    reasons: tuple[str, ...]


def eligibility_reasons(
    record: RegisteredAgent,
    *,
    now: datetime,
    policy: ReadinessPolicy,
    required_capabilities=frozenset(),
    allowed_permissions=frozenset(),
):
    if now.tzinfo is None:
        raise ValueError("aware registry clock required")
    manifest = record.manifest
    reasons = []
    if not record.enabled:
        reasons.append("disabled")
    if not required_capabilities <= set(manifest.capabilities):
        reasons.append("capability_mismatch")
    if not manifest.permissions <= allowed_permissions:
        reasons.append("permission_denied")
    if int(manifest.manifest_version.split(".")[0]) != 1:
        reasons.append("manifest_version_incompatible")
    if manifest.a2a_protocol_version != "1.0" or manifest.a2a_protocol_binding != "JSONRPC":
        reasons.append("a2a_version_incompatible")
    for capability in required_capabilities:
        required = policy.required_agent_majors.get(capability)
        if required is not None and int(manifest.agent_version.split(".")[0]) != required:
            reasons.append("agent_version_incompatible")
            break
    health = manifest.health
    if health.status not in ({"healthy", "degraded"} if policy.allow_degraded else {"healthy"}):
        reasons.append("health_not_ready")
    if health.checked_at is None:
        reasons.append("health_unobserved")
    else:
        age = (now - health.checked_at).total_seconds()
        if age < 0:
            reasons.append("health_future")
        elif age > policy.max_health_age_seconds:
            reasons.append("health_stale")
    return tuple(reasons)
