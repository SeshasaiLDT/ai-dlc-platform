"""Manifest registration and policy-filtered discovery."""

from datetime import UTC, datetime

from .models import AgentHealth, AgentManifest, RegisteredAgent
from .ports import AgentRegistryRepository
from .readiness import AgentReadiness, ReadinessPolicy, eligibility_reasons


class AgentRegistry:
    def __init__(
        self, repository: AgentRegistryRepository, *, clock=lambda: datetime.now(UTC), policy=None
    ):
        self._repository = repository
        self._clock = clock
        self.policy = policy or ReadinessPolicy()

    def register(self, manifest: AgentManifest) -> RegisteredAgent:
        if not isinstance(manifest, AgentManifest):
            raise TypeError("AgentManifest required")
        current = self._repository.get(manifest.agent_id)
        revision = current.revision + 1 if current else 1
        record = RegisteredAgent(
            manifest=manifest,
            revision=revision,
            updated_at=self._clock(),
            enabled=current.enabled if current else True,
        )
        self._repository.put(record, expected_revision=current.revision if current else None)
        return record

    def get(self, agent_id: str) -> RegisteredAgent | None:
        return self._repository.get(agent_id)

    def discover(
        self,
        *,
        required_capabilities: frozenset[str] = frozenset(),
        allowed_permissions: frozenset[str] = frozenset(),
        include_unhealthy: bool = False,
    ) -> tuple[RegisteredAgent, ...]:
        """Return enabled manifests satisfying policy, in deterministic ID order."""
        now = self._clock()
        found = []
        for record in self._repository.list_all():
            reasons = eligibility_reasons(
                record,
                now=now,
                policy=self.policy,
                required_capabilities=required_capabilities,
                allowed_permissions=allowed_permissions,
            )
            if include_unhealthy:
                reasons = tuple(reason for reason in reasons if not reason.startswith("health_"))
            if not reasons:
                found.append(record)
        return tuple(sorted(found, key=lambda item: item.manifest.agent_id))

    def health(
        self, agent_id: str, *, allowed_permissions=frozenset(), required_capabilities=frozenset()
    ):
        """Policy-filtered query: unknown and unauthorized agent IDs are indistinguishable."""
        record = self.get(agent_id)
        if record is None or not record.manifest.permissions <= allowed_permissions:
            return None
        reasons = eligibility_reasons(
            record,
            now=self._clock(),
            policy=self.policy,
            required_capabilities=required_capabilities,
            allowed_permissions=allowed_permissions,
        )
        return AgentReadiness(
            agent_id=agent_id,
            revision=record.revision,
            health=record.manifest.health.model_copy(update={"message": None}),
            eligible=not reasons,
            reasons=reasons,
        )

    def observe_health(self, agent_id: str, health: AgentHealth, *, expected_revision: int):
        """Trusted health-monitor port; not exposed to agent/request permission claims."""
        health = AgentHealth.model_validate_json(health.model_dump_json())
        current = self.get(agent_id)
        if current is None or current.revision != expected_revision:
            raise ValueError("agent registry revision conflict")
        if health.checked_at is None or health.checked_at > self._clock():
            raise ValueError("health observation must have a current/past timestamp")
        previous = current.manifest.health.checked_at
        if previous is not None and health.checked_at < previous:
            raise ValueError("health observation cannot move backward")
        manifest = current.manifest.model_copy(update={"health": health})
        updated = current.model_copy(
            update={
                "manifest": manifest,
                "revision": current.revision + 1,
                "updated_at": self._clock(),
            }
        )
        self._repository.put(updated, expected_revision=expected_revision)
        return updated
