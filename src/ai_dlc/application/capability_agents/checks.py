"""Trusted validation (build/test) records.

A record is written only by the platform's own runtime, from the governed workspace's own result
for a command the platform ran, under the trusted execution identity. It is not an artifact, so no
user can upload one, and a model never writes or edits one. Verification trusts a check only when a
record exists whose execution, repository, profile and content identity match the reviewed subject.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Literal, Protocol

from pydantic import Field, model_validator

from ai_dlc.application.agent_harness.models import ContractModel

from .contracts import LogicalId, Sha256

CHECK_SCHEMA_VERSION = "1.0.0"


class CheckRecord(ContractModel):
    schema_version: Literal["1.0.0"] = CHECK_SCHEMA_VERSION
    record_id: str = Field(pattern=r"^chk-[0-9a-f]{32}$")
    initiative_id: str = Field(min_length=1, max_length=128)
    execution_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    repository_id: LogicalId
    build_profile_id: LogicalId
    kind: Literal["build", "test"]
    exit_code: int
    success: bool
    content_before: Sha256
    content_after: Sha256
    recorded_at: datetime

    @model_validator(mode="after")
    def consistent(self) -> CheckRecord:
        if self.success != (self.exit_code == 0):
            raise ValueError("success contradicts the exit code")
        if self.recorded_at.tzinfo is None:
            raise ValueError("recorded_at must be timezone-aware")
        return self

    @property
    def mutated(self) -> bool:
        return self.content_before != self.content_after


def record_id_for(
    *,
    initiative_id: str,
    execution_id: str,
    task_id: str,
    repository_id: str,
    build_profile_id: str,
    kind: str,
    exit_code: int,
    content_before: str,
    content_after: str,
) -> str:
    """Deterministic: recording the same observation twice is one record."""
    parts = (
        initiative_id,
        execution_id,
        task_id,
        repository_id,
        build_profile_id,
        kind,
        str(exit_code),
        content_before,
        content_after,
    )
    return "chk-" + hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:32]


class CheckRecordConflict(Exception):
    """A different record already exists under this identifier."""


class CheckRecordStore(Protocol):
    """Initiative-scoped, write-once. Production persistence must be shared and durable."""

    async def put_many(self, records: tuple[CheckRecord, ...]) -> None: ...

    async def get_many(
        self, initiative_id: str, record_ids: tuple[str, ...]
    ) -> dict[str, CheckRecord]: ...


class InMemoryCheckRecordStore:
    """Process-local. For tests and local runs only; not shared or durable."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], CheckRecord] = {}

    async def put_many(self, records: tuple[CheckRecord, ...]) -> None:
        for record in records:
            existing = self.records.get((record.initiative_id, record.record_id))
            if existing is not None and existing != record:
                raise CheckRecordConflict(record.record_id)
        for record in records:
            self.records.setdefault((record.initiative_id, record.record_id), record)

    async def get_many(
        self, initiative_id: str, record_ids: tuple[str, ...]
    ) -> dict[str, CheckRecord]:
        found = {}
        for record_id in record_ids:
            item = self.records.get((initiative_id, record_id))
            if item is not None:
                found[record_id] = item
        return found
