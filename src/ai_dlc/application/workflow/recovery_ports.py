"""Durable execution persistence contract; transactions never span remote calls."""

from typing import Protocol

from .recovery_models import ExecutionRecord


class ExecutionRepository(Protocol):
    """``initiative_id`` is always passed by RecoveryService.

    Shared operational storage keys every item by initiative and requires it. The local
    SQLite adapter is keyed by execution ID and ignores it; the service enforces the match.
    Transition rules live in ``recovery_rules`` and must be applied atomically.
    """

    def create(self, record: ExecutionRecord) -> ExecutionRecord: ...
    def get(self, execution_id: str, *, initiative_id: str | None = None) -> ExecutionRecord: ...
    def claim(
        self,
        execution_id: str,
        token: str,
        now,
        seconds: float,
        *,
        initiative_id: str | None = None,
    ) -> ExecutionRecord: ...
    def save(self, record: ExecutionRecord, token: str, now) -> ExecutionRecord: ...
    def cancel(
        self, execution_id: str, now, *, initiative_id: str | None = None
    ) -> ExecutionRecord: ...


class ExecutionPayloadStore(Protocol):
    """Immutable, content-addressed step payloads too large for an operational record."""

    def put(self, key: str, body: bytes) -> None:
        """Idempotent: writing the same key again is not an error."""

    def get(self, key: str) -> bytes: ...
