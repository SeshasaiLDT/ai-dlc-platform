"""AIDLC-62: workspace tasks on durable shared execution state.

Planning, recovery, authorization, the A2A client and the DynamoDB/S3 adapters are real.
The remote agent is the controlled SDK client from the Epic 7 recovery tests, and AWS is the
local doubles. Services are rebuilt from scratch to prove nothing depends on process state.
"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
import test_planning
import test_recovery
from support.operational_backend import BUCKET, TABLE, DynamoBackend
from test_gateway import USER, A
from test_planning import step

from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
from ai_dlc.application.planning import PlanError, PlanningService
from ai_dlc.application.workflow.recovery import RecoveryService
from ai_dlc.application.workspace.execution import (
    SubmitPlan,
    TaskExecutionService,
    derive_task_state,
)
from ai_dlc.application.workspace.ports import WorkspaceError
from ai_dlc.application.workspace.service import (
    CreateTask,
    CreateWorkspace,
    TaskRef,
    WorkspaceService,
)
from ai_dlc.domain.identity import InitiativeMembership, Principal, Role

AID = A.initiative.id
PEER = Principal("peer-user", "test")
STEPS = [
    step("inspect"),
    step("verify", "verification", ("inspect",), upstream_outputs={"evidence": "inspect"}),
]


class World:
    def __init__(self, tmp_path, monkeypatch, *, policy=None, inline_payload_bytes=32 * 1024):
        self.backend = DynamoBackend(AID, inline_payload_bytes=inline_payload_bytes)
        monkeypatch.setattr(test_recovery, "SQLiteExecutionRepository", self.backend.executions)
        monkeypatch.setattr(test_planning, "SQLitePlanRepository", self.backend.plans)
        self.f = test_recovery.fixture(tmp_path, policy=policy)
        self.policy = policy
        memberships = self.f.planning.contexts._memberships
        memberships._records[(PEER.subject_id, AID)] = InitiativeMembership(
            PEER.subject_id, AID, (Role.DEVELOPER,)
        )
        self.tasks = self.stack()
        self.workspaces = self.tasks.workspaces

    def stack(self):
        """A complete, newly constructed service stack over the same shared storage.

        Raw adapters are used here (no test binding), so this also proves the services name
        the initiative on every repository call.
        """
        f = self.f
        planning = PlanningService(
            f.planning.registry, f.planning.contexts, f.planning.authorization,
            self.backend.raw_plans(), clock=f.clock,
        )  # fmt: skip
        recovery = RecoveryService(
            planning, f.orchestrator, self.backend.raw_executions(),
            policy=self.policy, clock=f.clock, poll_seconds=0.005,
        )  # fmt: skip
        workspaces = WorkspaceService(
            f.planning.contexts, f.planning.authorization,
            DynamoDbWorkspaceRepository(self.backend.dynamodb, TABLE), clock=f.clock,
        )  # fmt: skip
        return TaskExecutionService(workspaces, planning, recovery, clock=f.clock)

    def task(self, principal=USER, *, visibility="private", steps=STEPS, start=True):
        workspace = self.workspaces.create(
            CreateWorkspace(initiative_id=AID, name="Checkout", visibility=visibility), principal
        )
        task = self.workspaces.create_task(
            CreateTask(initiative_id=AID, workspace_id=workspace.workspace_id, title="Investigate"),
            principal,
        )
        ref = TaskRef(initiative_id=AID, workspace_id=workspace.workspace_id, task_id=task.task_id)
        if steps is not None:
            self.tasks.submit_plan(SubmitPlan(**ref.model_dump(), steps=steps), principal)
            if start:
                self.tasks.start(ref, principal)
        return ref

    def items(self, prefix=""):
        table = self.backend.dynamodb._tables[TABLE]["items"]
        return {key: item for key, item in table.items() if key[0].startswith(prefix)}


def run(coroutine):
    return asyncio.run(coroutine)


def code(call, kind=WorkspaceError):
    with pytest.raises(kind) as error:
        call()
    return error.value.code


def test_task_completes_through_fresh_instances_with_one_lineage(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    ref = w.task(steps=None)
    assert code(lambda: w.tasks.start(ref, USER)) == "plan_required"
    assert code(lambda: run(w.tasks.resume(ref, USER))) == "execution_required"
    assert w.tasks.status(ref, USER).task.waiting_reason == "not_started"

    planned = w.tasks.submit_plan(SubmitPlan(**ref.model_dump(), steps=STEPS), USER).task
    assert planned.plan_id and planned.plan_initiative_revision == 1
    # Accepted plans are immutable: the same submission is idempotent, another conflicts.
    assert w.stack().submit_plan(SubmitPlan(**ref.model_dump(), steps=STEPS), USER).task == (
        planned
    )
    changed = SubmitPlan(**ref.model_dump(), steps=[step("other")])
    assert code(lambda: w.tasks.submit_plan(changed, USER), PlanError) == "plan_conflict"

    started = w.tasks.start(ref, USER)
    execution_id = started.task.execution_id
    assert (started.task.state, started.task.waiting_reason) == ("waiting", "queued")
    assert started.task.execution_initiative_revision == 1 and not w.f.calls
    assert w.stack().start(ref, USER).task.execution_id == execution_id
    reference = w.workspaces.repository.find_task_reference(AID, execution_id)
    assert (reference.task_id, reference.workspace_id) == (ref.task_id, ref.workspace_id)
    assert w.workspaces.repository.find_task_reference("initiative-beta", execution_id) is None

    # Persisted before dispatch: a brand-new stack resumes from storage alone.
    done = run(w.stack().resume(ref, USER))
    assert (done.task.state, done.task.waiting_reason) == ("completed", None)
    assert done.task.execution_state == "succeeded" and len(w.f.calls) == 2
    execution = done.execution
    assert "claim_token" not in execution
    assert all("endpoint" not in a for s in execution["steps"] for a in s["attempts"])
    assert execution["steps"][0]["result"]["output"]["evidence"] == [{"source_id": "source-1"}]
    assert execution["steps"][0]["result"]["evidence_metadata"]["citations"]
    # One identifier follows the task through planning, recovery and the A2A wire.
    assert execution["request_id"] == execution["correlation_id"] == ref.task_id
    for wire in w.f.calls:
        lineage = test_recovery.json_format.MessageToDict(wire.metadata)["ai_dlc"]
        assert lineage["correlation_id"] == ref.task_id
        assert lineage["session_id"] == execution_id
        assert lineage["trace_id"] == execution["trace_id"]

    # Completed work is never dispatched again, by any instance.
    again = run(w.stack().resume(ref, USER))
    assert again.execution == execution and len(w.f.calls) == 2
    assert w.stack().status(ref, USER).task == done.task
    assert w.workspaces.get_task(ref, USER).state == "completed"


def test_waiting_running_failed_states_and_retry_are_projected(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    ref = w.task(steps=[step("a"), step("b", deps=("a",)), step("c")])
    w.f.modes.extend(["rejected", "success"])
    first = run(w.tasks.resume(ref, USER))
    assert [s["state"] for s in first.execution["steps"]] == ["failed", "succeeded", "blocked"]
    assert (first.task.state, first.task.waiting_reason) == ("waiting", "retry_backoff")
    assert first.execution["steps"][0]["attempts"][0]["retry_eligible"]
    assert first.execution["steps"][2]["result"]["blocked_dependencies"] == ["a"]
    independent = first.execution["steps"][1]

    # Before the persisted backoff elapses a fresh worker dispatches nothing.
    early = run(w.stack().resume(ref, USER))
    assert early.task.waiting_reason == "retry_backoff" and len(w.f.calls) == 2
    w.f.clock.advance(3)
    last = run(w.stack().resume(ref, USER))
    assert last.task.state == "completed" and len(w.f.calls) == 4
    assert last.execution["steps"][1] == independent  # preserved success, not re-run


def test_permanent_failure_keeps_successes_and_blocks_dependents(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    ref = w.task(steps=[step("a"), step("b"), step("c", deps=("b",))])
    w.f.modes.extend(["success", "failed"])
    failed = run(w.tasks.resume(ref, USER))
    assert [s["state"] for s in failed.execution["steps"]] == ["succeeded", "failed", "blocked"]
    assert (failed.task.state, failed.task.waiting_reason) == ("failed", None)
    assert failed.execution["state"] == "partial"
    error = failed.execution["steps"][1]["result"]["error"]
    assert error["code"] == "remote_execution_failed" and "SECRET" not in json.dumps(
        failed.execution
    )
    # Not retry safe: repeating resume never sends the failed step again.
    w.f.clock.advance(1000)
    assert run(w.stack().resume(ref, USER)).task.state == "failed" and len(w.f.calls) == 2


def test_uncertain_remote_outcome_waits_for_reconciliation_and_is_not_redispatched(
    tmp_path, monkeypatch
):
    w = World(tmp_path, monkeypatch)
    ref = w.task()
    w.f.modes.append("pending")
    first = run(w.tasks.resume(ref, USER))
    assert (first.task.state, first.task.waiting_reason) == (
        "waiting",
        "reconciliation_required",
    )
    assert first.execution["steps"][0]["attempts"][0]["remote_task_id"] == "remote-1"
    final = run(w.stack().resume(ref, USER))
    assert final.task.state == "completed"
    assert w.f.controls == [("get", "remote-1")] and len(w.f.calls) == 2

    # A crash after send leaves durable intent; a new worker never blindly re-sends it.
    crash = w.task()
    w.f.modes.append("crash")
    with pytest.raises(test_recovery.Crash):
        run(w.tasks.resume(crash, USER))
    w.f.clock.advance(11)
    after = run(w.stack().resume(crash, USER))
    assert after.task.waiting_reason == "reconciliation_required"
    assert len(w.f.calls) == 3 and after.execution["steps"][0]["state"] == "uncertain"


def test_running_is_visible_and_cancellation_reaches_a_live_worker(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    ref = w.task()
    w.f.modes.append("block")

    async def scenario():
        worker = asyncio.create_task(w.tasks.resume(ref, USER))
        await w.f.started.wait()
        observer = w.stack()
        running = observer.status(ref, USER)
        assert (running.task.state, running.task.waiting_reason) == ("running", None)
        # A second worker does not compete for the lease; it reports persisted state.
        assert (await observer.resume(ref, USER)).task.state == "running"
        cancelling = await observer.cancel(ref, USER)
        assert cancelling.execution["cancel_requested"]
        result = await asyncio.wait_for(worker, 2)
        assert result.execution["steps"][1]["state"] == "cancelled"
        return result

    result = run(scenario())
    # The remote outcome is unknown, so the task is not reported as cleanly cancelled.
    assert result.execution["state"] == "uncertain" and result.execution["cancellation"] == (
        "unknown"
    )
    assert (result.task.state, result.task.waiting_reason) == ("waiting", "cancellation_pending")
    assert len(w.f.calls) == 1

    queued = w.task()
    cancelled = run(w.stack().cancel(queued, USER))
    assert (cancelled.task.state, cancelled.execution["cancellation"]) == (
        "cancelled",
        "confirmed",
    )
    assert run(w.stack().resume(queued, USER)).task.state == "cancelled" and len(w.f.calls) == 1


def test_only_the_owner_drives_a_task_and_readers_get_a_projection(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    ref = w.task(visibility="initiative")
    reader = w.tasks.status(ref, PEER)
    assert reader.view == "reader" and reader.execution is None
    assert reader.task.execution_id == w.tasks.status(ref, USER).task.execution_id
    for call in (
        lambda: w.tasks.start(ref, PEER),
        lambda: run(w.tasks.resume(ref, PEER)),
        lambda: run(w.tasks.cancel(ref, PEER)),
        lambda: w.tasks.submit_plan(SubmitPlan(**ref.model_dump(), steps=STEPS), PEER),
    ):
        assert code(call) == "authorization_failed"
    intruder = Principal("intruder", "test")
    assert code(lambda: w.tasks.status(ref, intruder)) == "authorization_failed"
    private = w.task()
    assert code(lambda: w.tasks.status(private, PEER)) == "workspace_not_found"
    foreign = ref.model_copy(update={"initiative_id": "initiative-beta"})
    assert code(lambda: w.tasks.status(foreign, USER)) == "authorization_failed"
    assert not w.f.calls

    # Revoking the capability stops new work even though the plan was accepted earlier.
    w.f.planning.contexts._roles = type(w.f.planning.contexts._roles)(())
    w.f.planning.authorization._role_policy = w.f.planning.contexts._roles
    assert code(lambda: run(w.stack().resume(ref, USER)), PlanError) == "authorization_failed"
    assert not w.f.calls


def test_lost_link_write_is_repaired_by_repeating_start(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    ref = w.task(start=False)
    repository = w.workspaces.repository
    update = repository.update_task

    def lose(*args, **kwargs):
        repository.update_task = update
        raise WorkspaceError("workspace_storage_failed")

    repository.update_task = lose
    assert code(lambda: w.tasks.start(ref, USER)) == "workspace_storage_failed"
    # Admission committed, the link did not: nothing can be resumed through the task yet.
    assert w.workspaces.get_task(ref, USER).execution_id is None
    assert code(lambda: run(w.tasks.resume(ref, USER))) == "execution_required"
    linked = w.stack().start(ref, USER)
    headers = [k for k, item in w.items().items() if item["entity"]["S"] == "execution"]
    assert len(headers) == 1 and linked.task.execution_id in headers[0][0]

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = {
            view.task.execution_id
            for view in pool.map(lambda _: w.stack().start(ref, USER), range(4))
        }
    assert ids == {linked.task.execution_id}


def test_projection_is_monotonic_and_validated(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    ref = w.task()
    queued = w.tasks.recovery.status(w.tasks._control(w.workspaces.get_task(ref, USER)), USER)
    done = run(w.tasks.resume(ref, USER))
    # A slow worker holding an older execution revision cannot move the task backwards.
    assert w.tasks.project(done.task, queued) == done.task
    stale = done.task.model_copy(
        update={
            "state": "waiting",
            "waiting_reason": "queued",
            "execution_revision": queued.revision,
            "revision": done.task.revision + 1,
        }
    )
    assert (
        code(
            lambda: w.workspaces.repository.update_task(stale, expected_revision=done.task.revision)
        )
        == "stale_revision"
    )
    assert w.workspaces.get_task(ref, USER) == done.task
    other = queued.model_copy(update={"execution_id": "another"})
    assert code(lambda: w.tasks.project(done.task, other)) == "conflict"

    assert derive_task_state(None) == ("waiting", "not_started")
    assert derive_task_state(queued) == ("waiting", "queued")
    assert derive_task_state(queued.model_copy(update={"cancel_requested": True})) == (
        "waiting",
        "cancellation_pending",
    )
    for state, expected in (
        ("active", ("running", None)),
        ("uncertain", ("waiting", "reconciliation_required")),
        ("failed", ("failed", None)),
        ("partial", ("failed", None)),
        ("cancelled", ("cancelled", None)),
    ):
        assert derive_task_state(queued.model_copy(update={"state": state})) == expected


def test_execution_is_split_into_bounded_items_and_large_outputs_leave_the_table(
    tmp_path, monkeypatch
):
    w = World(tmp_path, monkeypatch, inline_payload_bytes=4096)
    blob = "x" * 60_000
    chain = [
        dict(step("s1"), invocation={"input": {"blob": blob}}),
        dict(
            step("s2", deps=("s1",), upstream_outputs={"up": "s1"}),
            invocation={"input": {"blob": blob}},
        ),
        dict(
            step("s3", deps=("s2",), upstream_outputs={"up": "s2"}),
            invocation={"input": {"blob": blob}},
        ),
        dict(
            step("s4", deps=("s3",), upstream_outputs={"up": "s3"}),
            invocation={"input": {"blob": blob}},
        ),
    ]
    ref = w.task(steps=chain)
    done = run(w.stack().resume(ref, USER))
    assert done.task.state == "completed"
    execution_id = done.task.execution_id
    # The whole record is far larger than one DynamoDB item may be.
    assert len(json.dumps(done.execution)) > 400_000
    items = w.items(f"INIT#{AID}#EXEC#{execution_id}")
    assert sorted(sk for _, sk in items) == [
        "META",
        "STEP#000",
        "STEP#001",
        "STEP#002",
        "STEP#003",
        "TASKREF",
    ]
    assert all(len(json.dumps(item)) < 8192 for item in items.values())
    assert all(key[0].startswith(f"INIT#{AID}#") for key in w.items())
    # Payloads are immutable objects in the execution's own, initiative-scoped namespace.
    keys = w.backend.s3.keys(BUCKET)
    assert len(keys) == 4
    assert all(k.startswith(f"execution-payloads/{AID}/{execution_id}/") for k in keys)
    puts = [call for name, call in w.backend.s3.calls if name == "put_object"]
    assert all(call["IfNoneMatch"] == "*" and call["ChecksumSHA256"] for call in puts)

    # A fresh adapter with a cold cache reassembles and verifies the full record.
    fresh = w.backend.raw_executions().get(execution_id, initiative_id=AID)
    assert fresh.steps[3].result.output["inputs"]["up"]["inputs"]["up"]["inputs"]["blob"] == blob
    assert (
        code(
            lambda: w.backend.raw_executions().get(execution_id, initiative_id="initiative-beta"),
            PlanError,
        )
        == "execution_not_found"
    )

    # Corrupt or missing bytes fail the read; a partial record is never returned.
    w.backend.s3.corrupt(BUCKET, keys[0], b"{}")
    assert (
        code(lambda: w.backend.raw_executions().get(execution_id, initiative_id=AID), PlanError)
        == "execution_storage_failed"
    )
    assert code(lambda: w.stack().status(ref, USER), PlanError) == "execution_storage_failed"


def test_oversized_payload_and_failed_transactions_do_not_corrupt_state(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    ref = w.task()
    repository = w.tasks.recovery.repository
    repository._max = 16  # nothing a real agent returns fits: the step cannot be recorded
    assert code(lambda: run(w.tasks.resume(ref, USER)), PlanError) == "execution_storage_failed"
    repository._max = 16 * 1024 * 1024
    # The attempt intent and remote task ID were committed before the outcome write failed,
    # so a later worker reconciles that remote task instead of sending the step again.
    w.f.clock.advance(11)
    recovered = run(w.stack().resume(ref, USER))
    assert recovered.task.state == "completed"
    assert w.f.controls == [("get", "remote-1")] and len(w.f.calls) == 2
    assert len(recovered.execution["steps"][0]["attempts"]) == 1

    other = w.task()
    w.backend.dynamodb.fail("transact_write_items", "TransactionInProgressException")
    assert code(lambda: run(w.stack().resume(other, USER)), PlanError) == "execution_storage_failed"
    status = w.stack().status(other, USER)
    assert status.execution["steps"][0]["attempts"] == []


def test_resume_scheduler_can_discover_non_terminal_executions(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    first, second = w.task(), w.task()
    repository = w.backend.raw_executions()
    queued, cursor = repository.list_by_state(AID, "queued", limit=1)
    rest, end = repository.list_by_state(AID, "queued", limit=1, cursor=cursor)
    ids = {w.workspaces.get_task(r, USER).execution_id for r in (first, second)}
    assert set(queued + rest) == ids and end is None
    assert repository.list_by_state("initiative-beta", "queued") == ((), None)
    assert (
        code(
            lambda: repository.list_by_state("initiative-beta", "queued", cursor=cursor), PlanError
        )
        == "invalid_cursor"
    )
    run(w.tasks.resume(first, USER))
    remaining, _ = repository.list_by_state(AID, "queued")
    assert remaining == (w.workspaces.get_task(second, USER).execution_id,)
    assert repository.list_by_state(AID, "succeeded") == ((), None)


def test_http_host_runs_the_task_flow(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    app = RuntimeApp(
        Dependencies(
            SimpleNamespace(authenticate=lambda _: USER),
            w.f.orchestrator,
            workspaces=w.workspaces,
            tasks=w.tasks,
        )
    )

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://host",
            headers={"Authorization": "Bearer x"},
        ) as client:

            async def post(operation, request):
                response = await client.post(
                    "/invocations", json={"operation": operation, "request": request}
                )
                return response.status_code, response.json()

            _, workspace = await post("workspace.create", {"initiative_id": AID, "name": "W"})
            base = {"initiative_id": AID, "workspace_id": workspace["workspace_id"]}
            _, task = await post("task.create", {**base, "title": "Investigate"})
            ref = {**base, "task_id": task["task_id"]}
            assert await post("task.start", ref) == (409, {"error": "plan_required"})
            status, planned = await post("task.submit_plan", {**ref, "steps": STEPS})
            assert status == 200 and planned["task"]["plan_id"]
            assert (await post("task.submit_plan", {**ref, "steps": []}))[0] == 400
            status, started = await post("task.start", ref)
            assert status == 200 and started["task"]["waiting_reason"] == "queued"
            status, done = await post("task.resume", ref)
            assert status == 200 and done["task"]["state"] == "completed"
            assert "claim_token" not in done["execution"]
            assert (await post("task.status", ref))[1]["task"]["state"] == "completed"
            assert (await post("task.status", {**ref, "task_id": "missing"})) == (
                404,
                {"error": "task_not_found"},
            )
            assert (await post("task.cancel", {**ref, "principal_id": "x"}))[0] == 400

    run(scenario())
    assert len(w.f.calls) == 2


def test_pending_linked_approval_is_the_waiting_reason_before_admission(tmp_path, monkeypatch):
    from ai_dlc.application.workspace.service import LinkApproval
    from ai_dlc.domain.approval import ApprovalStatus

    w = World(tmp_path, monkeypatch)
    approval = SimpleNamespace(
        approval_id="approval-1", initiative_id=AID, status=ApprovalStatus.PENDING
    )
    w.workspaces.approvals = SimpleNamespace(get=lambda _: approval)
    ref = w.task(steps=None)
    assert w.tasks.status(ref, USER).task.waiting_reason == "not_started"
    w.workspaces.link_approval(LinkApproval(**ref.model_dump(), approval_id="approval-1"), USER)
    waiting = w.tasks.status(ref, USER).task
    assert (waiting.state, waiting.waiting_reason) == ("waiting", "approval_pending")
    assert w.workspaces.get_task(ref, USER) == waiting
    approval.status = ApprovalStatus.APPROVED
    assert w.tasks.status(ref, USER).task.waiting_reason == "not_started"
    # The approval never starts work by itself: admission still needs an explicit start.
    assert w.workspaces.get_task(ref, USER).execution_id is None and not w.f.calls


# -- "waiting for retry" follows the effective retry rules (PR #48 review) --------------------


def projected(view):
    return view.task.state, view.task.waiting_reason


ONE = [step("inspect")]


def rejected_once(tmp_path, monkeypatch, **policy):
    """A task whose only step was rejected once (a retryable failure)."""
    from ai_dlc.application.workflow.recovery_models import RetryPolicy

    w = World(tmp_path, monkeypatch, policy=RetryPolicy(**policy))
    ref = w.task(visibility="initiative", steps=ONE)
    w.f.modes.append("rejected")
    first = run(w.tasks.resume(ref, USER))
    assert first.execution["state"] == "failed"
    assert first.execution["steps"][0]["attempts"][-1]["retry_eligible"] is True
    return w, ref, first


def test_retryable_failure_waits_until_and_after_its_backoff(tmp_path, monkeypatch):
    w, ref, first = rejected_once(tmp_path, monkeypatch, backoff_seconds=2, execution_seconds=60)
    assert projected(first) == ("waiting", "retry_backoff")
    assert projected(w.stack().status(ref, USER)) == ("waiting", "retry_backoff")
    w.f.clock.advance(3)  # backoff over, retry now permitted and not yet taken
    assert projected(w.stack().status(ref, USER)) == ("waiting", "retry_backoff")
    assert w.stack().status(ref, PEER).task.waiting_reason == "retry_backoff"
    done = run(w.stack().resume(ref, USER))
    assert projected(done) == ("completed", None)


def test_expired_execution_is_failed_not_waiting_for_retry(tmp_path, monkeypatch):
    w, ref, first = rejected_once(tmp_path, monkeypatch, execution_seconds=10)
    assert projected(first) == ("waiting", "retry_backoff")
    calls, revision = len(w.f.calls), first.execution["revision"]
    w.f.clock.advance(11)  # beyond the execution deadline

    # Time alone changes the answer: no resume, no new execution revision.
    stale = w.stack().status(ref, USER)
    assert projected(stale) == ("failed", None) and stale.execution["revision"] == revision
    assert stale.execution["steps"][0]["attempts"][-1]["retry_eligible"] is True  # history
    # A reader of the shared workspace gets the same answer, without execution detail.
    reader = w.stack().status(ref, PEER)
    assert projected(reader) == ("failed", None) and reader.execution is None

    # The reviewed reproduction: resume through fresh service and repository instances.
    resumed = run(w.stack().resume(ref, USER))
    assert resumed.execution["state"] == "failed"
    assert resumed.execution["steps"][0]["result"]["error"]["code"] == "deadline_exceeded"
    assert projected(resumed) == ("failed", None) and len(w.f.calls) == calls
    for _ in range(2):
        assert projected(w.stack().status(ref, USER)) == ("failed", None)
        assert projected(run(w.stack().resume(ref, USER))) == ("failed", None)
    assert w.workspaces.get_task(ref, USER).state == "failed"


def test_resume_after_the_deadline_reports_failed_without_a_prior_status(tmp_path, monkeypatch):
    w, ref, _ = rejected_once(tmp_path, monkeypatch, execution_seconds=10)
    w.f.clock.advance(11)
    resumed = run(w.stack().resume(ref, USER))
    assert resumed.execution["steps"][0]["result"]["error"]["code"] == "deadline_exceeded"
    assert projected(resumed) == ("failed", None)
    assert w.stack().status(ref, PEER).task.state == "failed"


def test_backoff_that_outlasts_the_deadline_is_not_a_pending_retry(tmp_path, monkeypatch):
    w, ref, first = rejected_once(tmp_path, monkeypatch, execution_seconds=10, backoff_seconds=30)
    # Still before the deadline, but the retry could only be dispatched after it.
    assert projected(first) == ("failed", None)
    assert projected(w.stack().status(ref, USER)) == ("failed", None)


def test_exhausted_attempts_do_not_leave_the_task_waiting(tmp_path, monkeypatch):
    w, ref, first = rejected_once(tmp_path, monkeypatch, max_attempts=2, backoff_seconds=1)
    assert projected(first) == ("waiting", "retry_backoff")
    w.f.clock.advance(2)
    w.f.modes.append("rejected")
    second = run(w.stack().resume(ref, USER))
    assert len(second.execution["steps"][0]["attempts"]) == 2
    assert projected(second) == ("failed", None)
    calls = len(w.f.calls)
    w.f.clock.advance(1000)
    assert projected(run(w.stack().resume(ref, USER))) == ("failed", None)
    assert len(w.f.calls) == calls


def test_tighter_current_policy_and_budget_are_respected(tmp_path, monkeypatch):
    from ai_dlc.application.planning.models import PlanLimits
    from ai_dlc.application.workflow.recovery_models import RetryPolicy

    w, ref, first = rejected_once(tmp_path, monkeypatch, max_attempts=3, execution_seconds=3600)
    assert projected(first) == ("waiting", "retry_backoff")
    stored, calls = w.policy, len(w.f.calls)
    w.f.clock.advance(5)  # the stored backoff has passed; a retry is permitted as stored

    # Fewer attempts allowed now than when the execution was admitted.
    w.policy = RetryPolicy(max_attempts=1)
    assert projected(w.stack().status(ref, USER)) == ("failed", None)
    # A shorter execution window now.
    w.policy = RetryPolicy(execution_seconds=1)
    assert projected(w.stack().status(ref, USER)) == ("failed", None)
    # A looser current policy cannot extend what was stored at admission.
    w.policy = RetryPolicy(max_attempts=10, execution_seconds=86400)
    assert projected(w.stack().status(ref, USER)) == ("waiting", "retry_backoff")

    # A delegation budget tightened below what has been used.
    w.policy = stored
    tight = w.stack()
    tight.planning.limits = PlanLimits(max_delegations=1)
    assert projected(tight.status(ref, USER)) == ("failed", None)
    spent = run(tight.resume(ref, USER))
    assert spent.execution["steps"][0]["result"]["error"]["code"] == "delegation_budget_exceeded"
    assert projected(spent) == ("failed", None) and len(w.f.calls) == calls
    # Under the stored limits again, and before the deadline, the retry is permitted.
    assert projected(w.stack().status(ref, USER)) == ("waiting", "retry_backoff")
    assert projected(run(w.stack().resume(ref, USER))) == ("completed", None)


def test_uncertain_outcome_is_not_reported_failed_when_the_deadline_passes(tmp_path, monkeypatch):
    from ai_dlc.application.workflow.recovery_models import RetryPolicy

    w = World(tmp_path, monkeypatch, policy=RetryPolicy(execution_seconds=10))
    ref = w.task(steps=ONE)
    w.f.modes.append("pending")
    unknown = run(w.tasks.resume(ref, USER))
    assert unknown.execution["state"] == "uncertain"
    assert projected(unknown) == ("waiting", "reconciliation_required")
    w.f.clock.advance(11)  # beyond the local execution deadline
    late = w.stack().status(ref, USER)
    # Not failed, not cancelled: the remote outcome is still unknown.
    assert projected(late) == ("waiting", "reconciliation_required")
    assert late.execution["steps"][0]["state"] == "uncertain"
    # A resume past the deadline asks the remote for the outcome. It neither redispatches
    # nor declares failure, and the remote's real result is what gets recorded.
    calls = len(w.f.calls)
    reconciled = run(w.stack().resume(ref, USER))
    assert w.f.controls == [("get", "remote-1")] and len(w.f.calls) == calls  # no new send
    assert reconciled.execution["steps"][0]["state"] == "succeeded"
    assert len(reconciled.execution["steps"][0]["attempts"]) == 1
    assert projected(reconciled) == ("completed", None)


def test_retry_decision_is_the_rule_dispatch_and_projection_share(tmp_path, monkeypatch):
    from datetime import timedelta

    from ai_dlc.application.workflow.recovery_models import RetryPolicy
    from ai_dlc.application.workflow.recovery_rules import retry_decision

    w, ref, first = rejected_once(tmp_path, monkeypatch, backoff_seconds=2, execution_seconds=60)
    record = w.tasks.recovery.repository.get(first.task.execution_id, initiative_id=AID)
    item, policy, now = record.steps[0], w.policy, w.f.clock()

    def decide(at=now, policy=policy, budget=32, record=record, item=item):
        return retry_decision(record, item, now=at, policy=policy, max_delegations=budget)

    assert decide() == "backoff"
    assert decide(now + timedelta(seconds=3)) == "ready"
    assert decide(now + timedelta(seconds=61)) == "deadline_exceeded"
    assert decide(policy=RetryPolicy(max_attempts=1)) == "attempts_exhausted"
    assert decide(budget=1) == "delegation_budget_exceeded"
    assert decide(policy=RetryPolicy(execution_seconds=1, backoff_seconds=2)) == "deadline_exceeded"
    spent = item.model_copy(
        update={
            "attempts": (
                *item.attempts[:-1],
                item.attempts[-1].model_copy(update={"retry_eligible": False, "retry_at": None}),
            )
        }
    )
    assert decide(item=spent) == "not_retryable"
    # Projection without the clock and policy cannot guess: it refuses.
    with pytest.raises(TypeError):
        derive_task_state(record)
    assert derive_task_state(record, now=now, policy=policy, max_delegations=32) == (
        "waiting",
        "retry_backoff",
    )
    assert derive_task_state(
        record, now=now + timedelta(seconds=61), policy=policy, max_delegations=32
    ) == ("failed", None)
