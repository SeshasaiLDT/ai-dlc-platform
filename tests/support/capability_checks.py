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


def publish_trusted_implementation(
    world, output, execution_id, *, store_id="deliverables", initiative=None
):
    """Publish an implementation result as a succeeded step's output through the real service.

    Only the execution-status edge is a double; publishing and reading are the real services.
    """
    from types import SimpleNamespace

    from ai_dlc.application.artifacts.service import ArtifactService, PublishStepOutput
    from ai_dlc.application.workspace.service import CreateTask
    from ai_dlc.domain.identity import Capability
    from support.operational import OWNER

    where = world.workspace(**({"initiative": initiative} if initiative else {}))
    task = world.workspaces.create_task(
        CreateTask(
            initiative_id=where["initiative_id"],
            workspace_id=where["workspace_id"],
            title="Implement",
        ),
        OWNER,
    )
    repository = world.workspaces.repository
    stored = repository.get_task(where["initiative_id"], where["workspace_id"], task.task_id)
    repository.update_task(
        stored.model_copy(
            update={
                "plan_id": "plan-1",
                "plan_initiative_revision": 1,
                "execution_id": execution_id,
                "execution_initiative_revision": 1,
            }
        ),
        expected_revision=stored.revision,
    )
    step = SimpleNamespace(
        step_id="implement",
        state="succeeded",
        result=SimpleNamespace(
            output=output,
            agent_id="implementation-agent",
            capability=Capability.IMPLEMENTATION,
            remote_task_id=None,
            evidence_metadata=None,
        ),
        attempts=[SimpleNamespace(outcome="succeeded", number=1, agent_id="implementation-agent")],
    )
    execution = SimpleNamespace(execution_id=execution_id, trace_id="trace-1", steps=[step])
    service = ArtifactService(
        world.workspaces,
        world.artifacts.repository,
        world.artifacts.bodies,
        world.bindings,
        recovery=SimpleNamespace(status=lambda request, principal: execution),
        clock=world.clock,
    )
    world.artifacts = service
    return service.publish_step_output(
        PublishStepOutput(
            **where,
            task_id=task.task_id,
            step_id="implement",
            kind="implementation_result",
            title="Implementation result",
            store_id=store_id,
        ),
        OWNER,
    ).artifact
