"""Trusted validation fixtures: records written the way the runtime writes them."""

import asyncio
import json

from ai_dlc.application.capability_agents.artifacts import ArtifactSnapshot
from ai_dlc.application.capability_agents.checks import (
    CheckRecord,
    InMemoryCheckRecordStore,
    record_id_for,
)
from ai_dlc.application.capability_agents.contracts import ImplementationOutput
from support.capability_samples import implementation_output

IDENTITY = "a" * 64
EXECUTION = "exec-impl-1"
NOW = __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("datetime").UTC)


def make_record(
    initiative_id,
    *,
    kind="build",
    exit_code=0,
    profile="gradle",
    repository="repo-a",
    execution=EXECUTION,
    before=IDENTITY,
    after=IDENTITY,
) -> CheckRecord:
    fields = dict(
        initiative_id=initiative_id,
        execution_id=execution,
        task_id="task-1",
        repository_id=repository,
        build_profile_id=profile,
        kind=kind,
        exit_code=exit_code,
        content_before=before,
        content_after=after,
    )
    return CheckRecord(
        record_id=record_id_for(**fields), success=exit_code == 0, recorded_at=NOW, **fields
    )


def trusted_subject(
    store: InMemoryCheckRecordStore,
    initiative_id: str,
    runs=(("build", 0), ("test", 0)),
    *,
    persist=True,
    artifact_id="impl-1",
    identity=IDENTITY,
    **snapshot,
) -> ArtifactSnapshot:
    """An implementation result whose validation is backed by records in ``store``."""
    validation = []
    for kind, exit_code in runs:
        record = make_record(initiative_id, kind=kind, exit_code=exit_code, after=identity)
        if persist:
            asyncio.run(store.put_many((record,)))
        validation.append(
            {
                "kind": kind,
                "build_profile_id": "gradle",
                "repository_id": "repo-a",
                "status": "passed" if exit_code == 0 else "failed",
                "exit_code": exit_code,
                "summary": "",
                "content_identity": identity,
                "mutated_content": False,
                "applies_to_final": exit_code == 0,
                "record_id": record.record_id,
                "verified": True,
            }
        )
    body = implementation_output(
        validation=validation, content_identity=identity, workspace_state="changed"
    )
    text = ImplementationOutput.model_validate(body).model_dump_json()
    fields = dict(
        artifact_id=artifact_id,
        kind="implementation_result",
        status="published",
        sha256="b" * 64,
        approved=False,
        text=text,
        prior_attempts=0,
        predecessor_ids=(),
        revision=1,
        store_id="artifact-store",
        producer_status="verified",
        producer_capability="implementation",
        lineage_execution_id=EXECUTION,
    )
    return ArtifactSnapshot(**(fields | snapshot))


def uploaded_subject(validation, **snapshot) -> ArtifactSnapshot:
    """What a user can upload: arbitrary JSON claiming passing validation."""
    fields = dict(
        artifact_id="impl-1",
        kind="implementation_result",
        status="published",
        sha256="b" * 64,
        approved=False,
        text=json.dumps({"validation": validation}),
        prior_attempts=0,
        predecessor_ids=(),
        revision=1,
        store_id="artifact-store",
    )
    return ArtifactSnapshot(**(fields | snapshot))
