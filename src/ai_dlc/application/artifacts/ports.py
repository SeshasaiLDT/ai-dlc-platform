"""Artifact metadata and body boundaries. Consumers never see a bucket or a prefix."""

from typing import Protocol

from ai_dlc.application.resource_bindings.models import ArtifactStoreBinding
from ai_dlc.application.workspace.models import ArtifactLink, Page

from .models import ArtifactApproval, ArtifactEdge, ArtifactRecord


class ArtifactError(Exception):
    """Safe application error with a stable code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class ArtifactRepository(Protocol):
    """Initiative-scoped metadata. There is no update or delete of a published artifact."""

    def reserve(self, record: ArtifactRecord) -> ArtifactRecord:
        """Insert a `pending` record; ``ArtifactError("conflict")`` if the ID exists."""

    def get(self, initiative_id: str, artifact_id: str) -> ArtifactRecord | None: ...

    def publish(self, record: ArtifactRecord, *, audit=()) -> ArtifactRecord:
        """`pending` -> `published` with its links and edges in one atomic write.

        Every predecessor must still be a published artifact of the same initiative.
        """

    def abandon(self, record: ArtifactRecord, *, audit=()) -> ArtifactRecord:
        """`pending` -> `abandoned`. A published artifact can never be abandoned."""

    def approve(self, approval: ArtifactApproval, *, audit=()) -> ArtifactApproval:
        """Write once, and only for a published artifact."""

    def get_approval(self, initiative_id: str, artifact_id: str) -> ArtifactApproval | None: ...

    def list_workspace(
        self, initiative_id: str, workspace_id: str, *, limit: int, cursor: str | None
    ) -> Page[ArtifactLink]: ...

    def list_task(
        self,
        initiative_id: str,
        workspace_id: str,
        task_id: str,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page[ArtifactLink]: ...

    def successors(
        self, initiative_id: str, artifact_id: str, *, limit: int, cursor: str | None
    ) -> Page[ArtifactEdge]: ...

    def list_pending(
        self, initiative_id: str, *, limit: int, cursor: str | None
    ) -> Page[ArtifactRecord]:
        """Unfinished publications, oldest first, for reconciliation."""


class ArtifactBodyStore(Protocol):
    """Canonical immutable bodies. The binding is resolved by the registry, never by a caller."""

    def write(
        self, binding: ArtifactStoreBinding, key: str, body: bytes, *, media_type: str
    ) -> None:
        """Create only. Re-writing identical bytes at the same key is not an error."""

    def describe(self, binding: ArtifactStoreBinding, key: str) -> tuple[int, str] | None:
        """(size, hex SHA-256) or None when absent."""

    def read(self, binding: ArtifactStoreBinding, key: str, *, sha256: str) -> bytes:
        """Bytes verified against ``sha256``."""

    def delete(self, binding: ArtifactStoreBinding, key: str) -> None: ...
