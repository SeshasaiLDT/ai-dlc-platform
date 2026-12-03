"""Read access to immutable artifacts for agents, over the existing ArtifactService.

The agent never receives a store, bucket or path. ``ArtifactReader`` returns what the artifact
service already authorized for the trusted principal, with the recorded digest and approval.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import Protocol

from ai_dlc.application.agent_harness import AgentContext
from ai_dlc.application.artifacts.service import ArtifactRef, ArtifactService

MAX_BODY_CHARS = 12000


@dataclass(frozen=True)
class ArtifactSnapshot:
    artifact_id: str
    kind: str
    status: str
    sha256: str
    approved: bool  # an approval exists and is bound to exactly this digest
    text: str  # decoded, bounded body
    # Same-kind ancestors on the derivation chain: attempt history for revision rounds.
    prior_attempts: int
    predecessor_ids: tuple[str, ...]
    revision: int
    store_id: str = "artifact-store"
    producer_agent_id: str | None = None
    producer_model_id: str | None = None
    # Platform-observed provenance (set only by publishing a succeeded step's own output).
    # "verified" means the platform dispatched that agent; it says nothing about checks.
    producer_status: str = "unavailable"
    producer_capability: str | None = None
    lineage_execution_id: str | None = None
    content_verified: bool = True  # the body hashes to the recorded digest


class ArtifactReader(Protocol):
    async def read(self, artifact_id: str, context: AgentContext) -> ArtifactSnapshot | None:
        """None when absent or not readable by the trusted principal (never distinguished)."""
        ...


class ArtifactServiceReader:
    def __init__(self, service: ArtifactService) -> None:
        self._service = service

    async def read(self, artifact_id: str, context: AgentContext) -> ArtifactSnapshot | None:
        ref = ArtifactRef(initiative_id=context.initiative_id, artifact_id=artifact_id)
        try:
            view = self._service.get(ref, context.principal)
            body = self._service.body(ref, context.principal)
            lineage = self._service.lineage(ref, context.principal)
        except Exception:  # unreadable, missing or store failure: treated alike
            return None
        record = view.artifact
        raw = base64.b64decode(body.body_base64)
        return ArtifactSnapshot(
            artifact_id=record.artifact_id,
            kind=record.kind,
            status=record.status,
            sha256=record.sha256,
            approved=view.approval is not None and view.approval.sha256 == record.sha256,
            text=raw.decode("utf-8", errors="replace")[:MAX_BODY_CHARS],
            prior_attempts=sum(
                1 for item in lineage.ancestors if item.artifact.kind == record.kind
            ),
            predecessor_ids=tuple(item.artifact_id for item in record.predecessors),
            revision=record.revision,
            store_id=record.store_id,
            producer_agent_id=record.producer.agent_id,
            producer_model_id=record.model.model_id,
            producer_status=record.producer.status,
            producer_capability=record.producer.capability,
            lineage_execution_id=record.lineage.execution_id if record.lineage else None,
            content_verified=hashlib.sha256(raw).hexdigest() == record.sha256,
        )
