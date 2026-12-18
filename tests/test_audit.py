"""AIDLC-66: append-only audit trail, committed atomically with the changes it records."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
import test_approval
import test_artifact_registry
import test_task_execution
from support.operational import ADMIN, OUTSIDER, OWNER, PEER, TABLE, VIEWER
from test_gateway import USER, A, B
from test_planning import step
from test_task_execution import code
from test_workspace_service import World, ref

from ai_dlc.adapters.approval import InMemoryApprovalRepository
from ai_dlc.adapters.audit.dynamodb import DynamoDbAuditStore
from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.adapters.orchestrator.operations import OPERATIONS
from ai_dlc.adapters.s3.objects import S3ExecutionPayloadStore
from ai_dlc.adapters.workflow.dynamodb import DynamoDbExecutionRepository
from ai_dlc.application.artifacts import ArtifactError
from ai_dlc.application.audit import (
    Actor,
    AuditError,
    AuditEvent,
    AuditQueryService,
    AuditTrail,
    ListAuditEvents,
    RedactionPolicy,
)
from ai_dlc.application.audit.models import REDACTED, TRUNCATED
from ai_dlc.application.audit.trail import (
    AuditingApprovalRepository,
    AuthorizationAuditBridge,
    BindingAuditBridge,
    ExecutionAudit,
    GatewayAuditBridge,
    RegistryAuditBridge,
)
from ai_dlc.application.authorization import AdminAction, AuthorizationRequest, AuthorizationService
from ai_dlc.application.gateway.router import GatewayTelemetryEvent
from ai_dlc.application.initiatives.models import RegistryEventType, RegistryMutationEvent
from ai_dlc.application.resource_bindings.models import (
    BindingEventType,
    BindingMutationEvent,
    ResourceBindingKey,
    ResourceType,
)
from ai_dlc.application.workspace.ports import WorkspaceError
from ai_dlc.application.workspace.service import (
    ArchiveWorkspace,
    CreateTask,
    UpdateWorkspace,
    WorkspaceRef,
)
from ai_dlc.domain.identity import AdminPermission

AID, BID = A.initiative.id, B.initiative.id


def audit_items(client):
    return [
        item
        for item in client._tables[TABLE]["items"].values()
        if item["entity"]["S"] == "audit_event"
    ]


def events(client):
    found = [AuditEvent.model_validate_json(item["doc"]["S"]) for item in audit_items(client)]
    return sorted(found, key=lambda event: (event.occurred_at, event.event_id))


def for_target(store, initiative, kind, target):
    page = store.list_target(initiative, kind, target, limit=100, cursor=None)
    assert page.next_cursor is None
    # Oldest first. The recovery test clock stands still, so execution events are ordered
    # by the committed execution revision they carry.
    return sorted(reversed(page.items), key=lambda e: (e.details.get("revision", 0), e.occurred_at))


# -- what an event contains ------------------------------------------------------------------


def test_state_changes_carry_actor_action_target_time_initiative_result_and_correlation():
    w = World()
    created = w.create(visibility="initiative")
    (event,) = events(w.client)
    assert event.actor == Actor(type="user", id=OWNER.subject_id, provider=OWNER.provider)
    assert (event.action, event.target_type, event.target_id) == (
        "workspace.created",
        "workspace",
        created.workspace_id,
    )
    assert event.occurred_at.tzinfo is not None and event.occurred_at <= w.clock.now
    assert (event.initiative_id, event.result, event.initiative_revision) == (AID, "success", 1)
    assert event.correlation_id and event.event_id
    assert event.details == {"visibility": "initiative"}

    w.service.update(
        UpdateWorkspace(**ref(created), expected_revision=1, description="internal note"), OWNER
    )
    task = w.service.create_task(CreateTask(**ref(created), title="Investigate"), OWNER)
    w.service.archive(ArchiveWorkspace(**ref(created), expected_revision=2), ADMIN)
    actions = [(e.action, e.actor.id, e.target_id) for e in events(w.client)]
    assert actions == [
        ("workspace.created", OWNER.subject_id, created.workspace_id),
        ("workspace.updated", OWNER.subject_id, created.workspace_id),
        ("task.created", OWNER.subject_id, task.task_id),
        ("workspace.archived", ADMIN.subject_id, created.workspace_id),
    ]
    updated, _, archived = events(w.client)[1:]
    # Which fields changed is recorded; the free text itself is not.
    assert updated.details == {"changed": ["description"], "visibility": "initiative"}
    assert "internal note" not in json.dumps([i["doc"]["S"] for i in audit_items(w.client)])
    assert archived.details == {"by_owner": False}
    # Every stored event lives under its initiative's key prefix.
    assert all(item["pk"]["S"].startswith(f"INIT#{AID}#AUDIT#") for item in audit_items(w.client))


def test_refused_and_repeated_operations_write_no_success_event():
    w = World()
    created = w.create()
    for call in (
        lambda: w.service.update(
            UpdateWorkspace(**ref(created), expected_revision=7, name="x"), OWNER
        ),
        lambda: w.service.update(
            UpdateWorkspace(**ref(created), expected_revision=1, name="x"), PEER
        ),
        lambda: w.create(OUTSIDER),
    ):
        with pytest.raises(WorkspaceError):
            call()
    w.service.archive(ArchiveWorkspace(**ref(created), expected_revision=1), OWNER)
    w.service.archive(ArchiveWorkspace(**ref(created), expected_revision=1), OWNER)  # idempotent
    assert [e.action for e in events(w.client)] == ["workspace.created", "workspace.archived"]


# -- atomicity and immutability --------------------------------------------------------------


def test_change_and_audit_event_commit_together_or_not_at_all():
    w = World()
    created = w.create()
    before = dict(w.client._tables[TABLE]["items"])

    # The audit item cannot be written (its key is taken): the change must not happen.
    (first,) = events(w.client)
    w.state.audit.id_factory = lambda _: first.event_id
    w.state.audit.clock = lambda: first.occurred_at
    assert code(w.create) == "workspace_storage_failed"
    assert (
        code(
            lambda: w.service.update(
                UpdateWorkspace(**ref(created), expected_revision=1, name="Renamed"), OWNER
            )
        )
        == "workspace_storage_failed"
    )
    assert w.client._tables[TABLE]["items"] == before
    assert w.service.open(WorkspaceRef(**ref(created)), OWNER).workspace.name == "Checkout"

    # Storage refuses the transaction: nothing is written either.
    w.state.audit.id_factory = lambda _: "evt-unused"
    w.state.audit.clock = w.clock
    w.client.fail("transact_write_items", "ProvisionedThroughputExceededException")
    assert code(w.create) == "workspace_storage_failed"
    assert w.client._tables[TABLE]["items"] == before


def test_events_cannot_be_modified_through_application_paths():
    w = World()
    w.create()
    store = DynamoDbAuditStore(w.client, TABLE)
    trail = AuditTrail(store, clock=w.clock)
    (event,) = events(w.client)

    # The store, the trail and the query service expose no way to change or remove an event.
    for thing in (store, trail, w.state.audit_queries):
        public = {name for name in dir(thing) if not name.startswith("_")}
        assert not {n for n in public if n.startswith(("update", "delete", "remove", "put"))}
    assert {n for n in dir(store) if not n.startswith("_")} == {
        "append", "list_day", "list_target",
    }  # fmt: skip
    # Appending an event that already exists is refused; the original is untouched.
    forged = event.model_copy(update={"result": "denied", "actor": Actor.system("forger")})
    with pytest.raises(AuditError, match="audit_unavailable"):
        trail.record(forged)
    assert not trail.try_record(forged) and trail.failures == 2
    assert events(w.client) == [event]
    # Events are frozen values and no host operation writes the trail.
    with pytest.raises(Exception, match="frozen"):
        event.result = "denied"
    assert {name for name in OPERATIONS if name.startswith("audit.")} == {
        "audit.list",
        "audit.platform",  # read-only as well: the platform-scoped view
    }
    # Every audit write is create-only.
    w.create()
    writes = [
        put
        for name, kwargs in w.client.calls
        if name == "transact_write_items"
        for item in kwargs["TransactItems"]
        if (put := item.get("Put")) and put["Item"]["entity"]["S"] == "audit_event"
    ]
    assert writes and all("attribute_not_exists" in put["ConditionExpression"] for put in writes)


# -- redaction -------------------------------------------------------------------------------


def test_sensitive_details_are_redacted_before_storage():
    w = World()
    trail = w.state.audit
    event = trail.record(
        trail.event(
            actor=Actor.agent("investigation-agent"),
            action="tool.write.completed",
            target_type="tool",
            target_id="jira.create_issue",
            initiative_id=AID,
            result="success",
            correlation_id="corr-1",
            details={
                "issue_key": "PAY-12",
                "password": "hunter2",
                "Authorization": "Bearer abc.def.ghi",
                "request_body": {"summary": "private"},
                "prompt": "summarize the customer's complaint",
                "note": "token is Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig",
                "aws": "AKIA" + "ABCDEFGHIJKLMNOP",  # assembled so scanners see no key literal
                "nested": {"api_key": "k", "count": 3, "deep": {"a": {"b": {"c": {"d": 1}}}}},
                "many": list(range(50)),
                "long": "x" * 5000,
                "object": object(),
            },
        )
    )
    details = event.details
    assert details["issue_key"] == "PAY-12" and details["nested"]["count"] == 3
    for key in ("password", "Authorization", "request_body", "prompt", "note", "aws", "object"):
        assert details[key] == REDACTED
    assert details["nested"]["api_key"] == REDACTED
    assert details["nested"]["deep"]["a"]["b"] == TRUNCATED
    assert len(details["many"]) == 21 and details["many"][-1] == TRUNCATED
    assert len(details["long"]) == 257
    stored = json.dumps([item["doc"]["S"] for item in audit_items(w.client)])
    for secret in ("hunter2", "abc.def.ghi", "private", "complaint", "eyJhbGci", "AKIAABCD"):
        assert secret not in stored

    policy = RedactionPolicy(extra_sensitive_keys=frozenset({"issue"}), max_chars=8)
    assert policy.redact({"issue_key": "PAY-12", "kind": "a-long-value"}) == {
        "issue_key": REDACTED,
        "kind": "a-long-v…",
    }
    assert policy.redact({"big": ["y" * 8] * 20, "more": {str(i): "z" * 8 for i in range(32)}})
    assert RedactionPolicy(max_bytes=64).redact({"k": ["value"] * 20}) == {
        "redacted": "details_too_large"
    }
    assert policy.redact("free text") == {"redacted": "details_not_an_object"}
    assert policy.redact(None) == {}
    with pytest.raises(ValueError):  # limits can be tightened, never loosened
        RedactionPolicy(max_bytes=10**6)
    # A caller cannot bypass the policy by constructing an oversized event directly.
    with pytest.raises(ValueError):
        AuditEvent(**{**event.model_dump(), "details": {"k": "v" * 9000}})
    with pytest.raises(ValueError):
        AuditEvent(**{**event.model_dump(), "action": "Not An Action"})


# -- execution, agents and writes ------------------------------------------------------------


def audited_tasks(tmp_path, monkeypatch):
    w = test_task_execution.World(tmp_path, monkeypatch)
    store = DynamoDbAuditStore(w.backend.dynamodb, TABLE)
    trail = AuditTrail(store, clock=w.f.clock)
    w.backend.raw_executions = lambda: DynamoDbExecutionRepository(
        w.backend.dynamodb,
        TABLE,
        S3ExecutionPayloadStore(w.backend.s3, test_task_execution.BUCKET),
        audit=ExecutionAudit(trail),
    )
    plain = w.stack

    def stack():
        tasks = plain()
        tasks.workspaces.audit = trail
        return tasks

    w.stack = stack
    w.tasks = stack()
    w.workspaces = w.tasks.workspaces
    return w, store, trail


def test_execution_and_agent_actions_are_audited_once_with_their_lineage(tmp_path, monkeypatch):
    w, store, _ = audited_tasks(tmp_path, monkeypatch)
    run = test_task_execution.run
    ref_ = w.task(steps=[step("a"), step("b", "verification", deps=("a",))], start=False)
    for _ in range(3):  # idempotent admission
        w.stack().start(ref_, USER)
    w.f.modes.extend(["rejected", "pending"])
    run(w.tasks.resume(ref_, USER))  # a fails, b is blocked
    w.f.clock.advance(3)
    run(w.stack().resume(ref_, USER))  # a retried: outcome unknown
    done = run(w.stack().resume(ref_, USER))  # reconciled, b runs
    assert done.task.state == "completed"
    for _ in range(2):  # nothing more is committed, so nothing more is audited
        run(w.stack().resume(ref_, USER))
        w.stack().status(ref_, USER)

    execution_id = done.task.execution_id
    record = w.tasks.recovery.repository.get(execution_id, initiative_id=AID)
    trail = for_target(store, AID, "execution", execution_id)
    assert [e.action for e in trail] == [
        "execution.admitted",
        "execution.state.failed",
        "execution.state.uncertain",
        "execution.state.succeeded",
    ]
    assert trail[0].actor == Actor(type="user", id=USER.subject_id, provider=USER.provider)
    assert trail[0].details == {"plan_id": record.plan_id, "steps": 2, "revision": 1}
    revisions = [e.details["revision"] for e in trail]
    assert revisions == sorted(set(revisions)) and revisions[-1] <= record.revision
    assert [e.result for e in trail] == ["success", "failure", "unknown", "success"]

    step_a, step_b = record.steps
    a_events = for_target(store, AID, "step", step_a.task_id)
    assert [(e.action, e.result) for e in a_events] == [
        ("step.attempt.failed", "failure"),
        ("step.attempt.uncertain", "unknown"),
        ("step.reconcile.succeeded", "success"),
    ]
    # The agent the platform dispatched to is the actor of its attempts.
    assert {e.actor.type for e in a_events} == {"agent"}
    assert a_events[0].actor.id == step_a.attempts[0].agent_id
    assert [e.reason_code for e in a_events] == ["remote_rejected", "remote_task_pending", None]
    assert [e.details["attempt"] for e in a_events] == [1, 2, 2]
    b_events = for_target(store, AID, "step", step_b.task_id)
    assert [e.action for e in b_events] == ["step.decided.blocked", "step.attempt.succeeded"]
    assert b_events[0].actor == Actor.system("recovery")
    every = [*trail, *a_events, *b_events]
    assert {(e.initiative_id, e.execution_id, e.correlation_id, e.trace_id) for e in every} == {
        (AID, execution_id, record.correlation_id, record.trace_id)
    }
    # The task-side changes are in the same trail.
    task_events = for_target(store, AID, "task", ref_.task_id)
    # (Both were written at the same instant of the stationary test clock.)
    assert sorted(e.action for e in task_events) == ["task.created", "task.plan_accepted"]
    # No step output, input or error text was copied into the trail.
    stored = json.dumps([i["doc"]["S"] for i in audit_items(w.backend.dynamodb)])
    assert '"output"' not in stored and '"input"' not in stored and "message" not in stored

    cancelled = w.task()
    run(w.stack().cancel(cancelled, USER))
    cancelled_id = w.tasks.status(cancelled, USER).task.execution_id
    assert [e.action for e in for_target(store, AID, "execution", cancelled_id)] == [
        "execution.admitted",
        "execution.cancel_requested",
        "execution.state.cancelled",
    ]


def test_execution_change_is_not_committed_without_its_audit_event(tmp_path, monkeypatch):
    w, store, trail = audited_tasks(tmp_path, monkeypatch)
    ref_ = w.task(start=False)
    trail.id_factory = lambda _: "taken"
    trail.record(
        trail.event(
            actor=Actor.system("test"),
            action="test.placeholder",
            target_type="test",
            target_id="x",
            initiative_id=AID,
            result="success",
            correlation_id="c",
            occurred_at=w.f.clock(),
        )
    )
    before = len(w.backend.dynamodb._tables[TABLE]["items"])
    with pytest.raises(Exception) as error:
        w.stack().start(ref_, USER)
    assert getattr(error.value, "code", None) in {"execution_conflict", "execution_storage_failed"}
    assert len(w.backend.dynamodb._tables[TABLE]["items"]) == before
    assert w.tasks.status(ref_, USER).task.execution_id is None


def test_a_save_too_large_for_one_transaction_is_summarized_not_dropped(tmp_path, monkeypatch):
    w, _, trail = audited_tasks(tmp_path, monkeypatch)
    run = test_task_execution.run
    ref_ = w.task(steps=[step("a"), step("b", "verification", deps=("a",))])
    w.f.modes.append("rejected")
    before = w.tasks.recovery.repository.get(
        w.tasks.status(ref_, USER).task.execution_id, initiative_id=AID
    )
    run(w.tasks.resume(ref_, USER))
    after = w.tasks.recovery.repository.get(before.execution_id, initiative_id=AID)
    full = ExecutionAudit(trail)(before, after)
    assert sum(e.target_type == "step" for e in full) >= 2
    summarized = ExecutionAudit(trail)(before, after, limit=1)
    assert [e.action for e in summarized if e.target_type == "step"] == []
    summary = summarized[-1]
    assert summary.action == "execution.steps.changed"
    assert summary.details["summarized"] == sum(e.target_type == "step" for e in full)
    assert {e.action for e in full if e.target_type != "step"} <= {e.action for e in summarized}


def test_artifact_publication_and_approval_are_audited_atomically():
    w = test_artifact_registry.World()
    store = DynamoDbAuditStore(w.client, TABLE)
    trail = AuditTrail(store, clock=w.clock)
    w.workspaces.audit = trail
    w.artifacts = w.service()
    w.artifacts.audit = trail
    where = w.workspace(visibility="initiative")
    design = w.publish(where, body=b"# very private design body")
    w.publish(where, body=b"# very private design body")  # the same publication, repeated
    assert code(lambda: w.artifacts.approve(w.ref(design), PEER), ArtifactError) == (
        "authorization_failed"
    )
    w.artifacts.approve(w.ref(design), ADMIN)
    assert code(lambda: w.artifacts.approve(w.ref(design), ADMIN), ArtifactError) == (
        "already_approved"
    )
    published, approved = for_target(store, AID, "artifact", design.artifact_id)
    assert (published.action, published.actor.id) == ("artifact.published", OWNER.subject_id)
    assert published.details == {
        "kind": "design",
        "workspace_id": design.workspace_id,
        "task_id": None,
        "sensitivity": design.sensitivity,
        "size_bytes": design.size_bytes,
    }
    assert (approved.action, approved.actor.id) == ("artifact.approved", ADMIN.subject_id)
    assert approved.details["sha256"] == design.sha256
    assert "very private" not in json.dumps([i["doc"]["S"] for i in audit_items(w.client)])

    # If the audit event cannot be written, the approval is not recorded.
    other = w.publish(where, body=b"another")
    w.client.fail("transact_write_items", "InternalServerError")
    assert code(lambda: w.artifacts.approve(w.ref(other), ADMIN), ArtifactError) == (
        "artifact_storage_failed"
    )
    assert w.artifacts.get(w.ref(other), OWNER).approval is None
    assert [e.action for e in for_target(store, AID, "artifact", other.artifact_id)] == [
        "artifact.published"
    ]


# -- bridges from existing sinks -------------------------------------------------------------


def test_authorization_decisions_are_audited_and_fail_closed():
    w = World()
    store = DynamoDbAuditStore(w.client, TABLE)
    trail = AuditTrail(store, clock=w.clock)
    authorization = AuthorizationService(w.memberships, w.roles, AuthorizationAuditBridge(trail))
    trusted = w.service.trusted(ADMIN, AID)

    def require(principal):
        authorization.require(
            AuthorizationRequest(
                principal, AID, AdminAction(AdminPermission.INITIATIVE_POLICY_MANAGE)
            ),
            profile=trusted.resolution.profile,
            initiative_revision=trusted.initiative_revision,
        )

    require(ADMIN)
    with pytest.raises(Exception):  # noqa: B017
        require(VIEWER)
    allowed, denied = events(w.client)
    assert (allowed.action, allowed.actor.id, allowed.result) == (
        "authorization.decision",
        ADMIN.subject_id,
        "success",
    )
    assert (denied.actor.id, denied.result, denied.target_id) == (VIEWER.subject_id, "denied", AID)
    assert denied.reason_code and denied.reason_code != "allowed"
    assert allowed.details["kind"] == "AdminAction" and allowed.correlation_id
    # Without a durable audit record, an otherwise allowed action is refused.
    w.client.fail("put_item", "InternalServerError")
    with pytest.raises(Exception):  # noqa: B017
        require(ADMIN)
    assert len(events(w.client)) == 2 and trail.failures == 1


def test_configuration_tool_and_approval_events_reach_the_same_trail():
    w = World()
    store = DynamoDbAuditStore(w.client, TABLE)
    trail = AuditTrail(store, clock=w.clock)
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)

    BindingAuditBridge(trail).publish(
        BindingMutationEvent(
            BindingEventType.UPDATED,
            ResourceBindingKey("runtime", AID, ResourceType.KNOWLEDGE, "code-knowledge"),
            3,
            now,
            "corr-binding",
        )
    )
    RegistryAuditBridge(trail, actor=Actor(type="user", id="platform-admin")).publish(
        RegistryMutationEvent(
            RegistryEventType.INITIATIVE_UPDATED, AID, now, {"revision": "4", "api_token": "s3cr3t"}
        )
    )
    gateway = GatewayAuditBridge(trail)
    for outcome in ("success", "denied", "error"):
        gateway.record(
            GatewayTelemetryEvent("corr-tool", "user-1", AID, "invoke", "jira.search", outcome, 12)
        )
    gateway.record(
        GatewayTelemetryEvent("corr-tool", "user-1", AID, "discovery", None, "success", 1)
    )

    binding = for_target(store, AID, "resource_binding", "knowledge:code-knowledge")[0]
    assert (binding.action, binding.correlation_id, binding.details) == (
        "configuration.binding.updated",
        "corr-binding",
        {"environment": "runtime", "revision": 3},
    )
    profile = for_target(store, AID, "initiative", AID)[0]
    assert (profile.action, profile.actor.id) == (
        "configuration.initiative_updated",
        "platform-admin",
    )
    assert profile.details == {"revision": "4", "api_token": REDACTED}
    tools = for_target(store, AID, "tool", "jira.search")
    assert sorted(e.result for e in tools) == ["denied", "failure", "success"]
    assert {(e.action, e.actor.id, e.correlation_id) for e in tools} == {
        ("tool.invoke", "user-1", "corr-tool")
    }

    # Approvals: the approval store stays the source of truth; committed changes are copied.
    approvals = World()
    approval_store = DynamoDbAuditStore(approvals.client, TABLE)
    approval_trail = AuditTrail(approval_store, clock=approvals.clock)
    service, _ = test_approval.setup(
        AuditingApprovalRepository(InMemoryApprovalRepository(), approval_trail)
    )
    pending = test_approval.pending(service, key="one")
    service.approve(
        pending.approval_id,
        test_approval.APPROVER,
        profile=test_approval.PROFILE,
        expected_version=1,
    )
    initiative = test_approval.PROFILE.initiative.id
    # Both copies carry timestamps from the approval records, so order them by version.
    requested, decided = sorted(
        for_target(approval_store, initiative, "approval", pending.approval_id),
        key=lambda event: event.details["version"],
    )
    assert (requested.action, requested.actor.id) == (
        "approval.pending",
        test_approval.REQUESTER.subject_id,
    )
    assert (decided.action, decided.actor.id, decided.result) == (
        "approval.approved",
        test_approval.APPROVER.subject_id,
        "success",
    )
    assert decided.details["version"] == 2 and "target" not in decided.details


# -- reading ---------------------------------------------------------------------------------


def test_only_initiative_administrators_read_their_own_trail():
    w = World()
    created = w.create()
    other = w.create(OUTSIDER, BID)
    for index in range(4):
        w.service.update(
            UpdateWorkspace(**ref(created), expected_revision=index + 1, name=f"N{index}"), OWNER
        )
    queries = w.state.audit_queries
    day = w.clock.now.date()

    first = queries.list(ListAuditEvents(initiative_id=AID, day=day, limit=2), ADMIN)
    rest = queries.list(
        ListAuditEvents(initiative_id=AID, day=day, limit=10, cursor=first.next_cursor), ADMIN
    )
    listed = [*first.items, *rest.items]
    assert len(first.items) == 2 and rest.next_cursor is None and len(listed) == 5
    assert [e.occurred_at for e in listed] == sorted((e.occurred_at for e in listed), reverse=True)
    assert {e.initiative_id for e in listed} == {AID}
    assert other.workspace_id not in {e.target_id for e in listed}
    by_target = queries.list(
        ListAuditEvents(initiative_id=AID, target_type="workspace", target_id=created.workspace_id),
        ADMIN,
    )
    assert len(by_target.items) == 5
    # Another initiative's target is simply not in this initiative's index partition.
    assert not queries.list(
        ListAuditEvents(initiative_id=AID, target_type="workspace", target_id=other.workspace_id),
        ADMIN,
    ).items
    assert not queries.list(
        ListAuditEvents(initiative_id=AID, day=datetime(2020, 1, 1).date()), ADMIN
    ).items

    for principal, initiative in ((OWNER, AID), (VIEWER, AID), (OUTSIDER, AID), (ADMIN, BID)):
        with pytest.raises(WorkspaceError, match="authorization_failed"):
            queries.list(ListAuditEvents(initiative_id=initiative, day=day), principal)
    with pytest.raises(WorkspaceError, match="invalid_cursor"):
        queries.list(ListAuditEvents(initiative_id=AID, day=day, cursor="bogus"), ADMIN)
    for bad in ({"target_type": "workspace"}, {"target_id": "x"},
                {"target_type": "workspace", "target_id": "x", "day": day}):  # fmt: skip
        with pytest.raises(ValueError):
            ListAuditEvents(initiative_id=AID, **bad)
    w.client.fail("query", "InternalServerError")
    with pytest.raises(WorkspaceError, match="audit_storage_failed"):
        queries.list(ListAuditEvents(initiative_id=AID, day=day), ADMIN)

    app = RuntimeApp(
        Dependencies(SimpleNamespace(authenticate=lambda _: ADMIN), None, audit=queries)
    )

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://host",
            headers={"Authorization": "Bearer x"},
        ) as client:  # fmt: skip

            async def post(request):
                return await client.post(
                    "/invocations", json={"operation": "audit.list", "request": request}
                )

            response = await post({"initiative_id": AID, "day": day.isoformat()})
            assert response.status_code == 200 and len(response.json()["items"]) == 5
            assert set(response.json()["items"][0]) >= {
                "actor", "action", "target_type", "target_id", "occurred_at", "initiative_id",
                "result", "correlation_id",
            }  # fmt: skip
            assert (await post({"initiative_id": BID})).status_code == 403
            assert (await post({"initiative_id": AID, "delete": True})).status_code == 400

    asyncio.run(scenario())
    assert isinstance(queries, AuditQueryService)
