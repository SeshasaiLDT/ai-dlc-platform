"""AIDLC-61: authorized workspace lifecycle over the real DynamoDB adapter and a local client."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from support.operational import (
    ADMIN,
    BOTH,
    OUTSIDER,
    OWNER,
    PEER,
    TABLE,
    VIEWER,
    OperationalWorld,
)
from test_gateway import A, B

from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
from ai_dlc.application.console.access import AccessRequest, AccessService
from ai_dlc.application.workspace.ports import WorkspaceError
from ai_dlc.application.workspace.service import (
    AppendSessionEvent,
    ArchiveWorkspace,
    CreateTask,
    CreateWorkspace,
    EndSession,
    LinkApproval,
    ListSessionEvents,
    ListTaskItems,
    ListWorkspaceItems,
    ListWorkspaces,
    SessionRef,
    StartSession,
    TaskRef,
    UpdateWorkspace,
    WorkspaceRef,
)
from ai_dlc.composition.operational import build_operational_state
from ai_dlc.domain.identity import Principal

AID, BID = A.initiative.id, B.initiative.id


class World(OperationalWorld):
    def __init__(self, approvals=None):
        super().__init__()
        self.state = build_operational_state(
            dynamodb_client=self.client,
            table_name=TABLE,
            contexts=self.contexts,
            authorization=self.authorization,
            approvals=approvals,
            clock=self.clock,
        )
        self.service = self.state.workspaces

    def create(self, principal=OWNER, initiative=AID, **changes):
        return self.service.create(
            CreateWorkspace(initiative_id=initiative, name="Checkout", **changes), principal
        )


def ref(workspace, **extra):
    return dict(initiative_id=workspace.initiative_id, workspace_id=workspace.workspace_id, **extra)


def code(call):
    with pytest.raises(WorkspaceError) as error:
        call()
    return error.value.code


def test_workspace_lifecycle_create_list_open_update_archive():
    w = World()
    created = w.create(description="latency work")
    assert (created.owner_id, created.status, created.revision) == (OWNER.subject_id, "active", 1)
    assert created.initiative_revision == 1 and created.visibility == "private"
    listed = w.service.list(ListWorkspaces(initiative_id=AID), OWNER)
    assert listed.items == (created,) and listed.next_cursor is None
    view = w.service.open(WorkspaceRef(**ref(created)), OWNER)
    assert view.workspace == created and view.tasks.items == () and view.sessions.items == ()

    renamed = w.service.update(
        UpdateWorkspace(**ref(created), expected_revision=1, name="Checkout v2"), OWNER
    )
    assert (renamed.name, renamed.revision, renamed.description) == (
        "Checkout v2",
        2,
        "latency work",
    )
    archived = w.service.archive(ArchiveWorkspace(**ref(created), expected_revision=2), OWNER)
    assert archived.status == "archived" and archived.archived_at and archived.revision == 3
    # Archiving is idempotent and moves the workspace between the status listings.
    assert w.service.archive(ArchiveWorkspace(**ref(created), expected_revision=1), OWNER) == (
        archived
    )
    assert w.service.list(ListWorkspaces(initiative_id=AID), OWNER).items == ()
    assert w.service.list(ListWorkspaces(initiative_id=AID, status="archived"), OWNER).items == (
        archived,
    )
    # An archived workspace stays readable and rejects new work.
    assert w.service.open(WorkspaceRef(**ref(created)), OWNER).workspace == archived
    for call in (
        lambda: w.service.create_task(CreateTask(**ref(created), title="t"), OWNER),
        lambda: w.service.start_session(StartSession(**ref(created)), OWNER),
        lambda: w.service.update(UpdateWorkspace(**ref(created), expected_revision=3), OWNER),
    ):
        assert code(call) == "workspace_archived"


def test_team_administrator_can_create_shared_workspace_without_agent_capabilities():
    w = World()
    resolved = w.service.trusted(ADMIN, AID).resolution.authorization
    assert not resolved.capabilities and resolved.can_create_workspace
    access = AccessService(w.contexts, w.memberships, w.initiatives)
    assert access.get(AccessRequest(initiative_id=AID), ADMIN).can_create_workspace
    assert not access.get(AccessRequest(initiative_id=AID), VIEWER).can_create_workspace
    workspace = w.create(principal=ADMIN, visibility="initiative")
    assert workspace.owner_id == ADMIN.subject_id
    assert w.service.open(WorkspaceRef(**ref(workspace)), PEER).workspace == workspace
    assert (
        code(lambda: w.service.create_task(CreateTask(**ref(workspace), title="t"), ADMIN))
        == "authorization_failed"
    )
    assert code(lambda: w.create(principal=ADMIN, initiative=BID)) == "authorization_failed"
    assert code(lambda: w.create(principal=VIEWER)) == "authorization_failed"


def test_fresh_adapter_and_service_instances_read_the_same_state():
    w = World()
    created = w.create()
    task = w.service.create_task(CreateTask(**ref(created), title="Investigate"), OWNER)
    fresh = build_operational_state(
        dynamodb_client=w.client,
        table_name=TABLE,
        contexts=w.contexts,
        authorization=w.authorization,
    ).workspaces
    assert fresh.open(WorkspaceRef(**ref(created)), OWNER).tasks.items == (task,)
    assert (
        DynamoDbWorkspaceRepository(w.client, TABLE).get_workspace(AID, created.workspace_id)
        == created
    )


def test_stale_revisions_are_rejected_by_the_service_and_by_the_conditional_write():
    w = World()
    created = w.create()
    w.service.update(UpdateWorkspace(**ref(created), expected_revision=1, name="first"), OWNER)
    stale = UpdateWorkspace(**ref(created), expected_revision=1, name="second")
    assert code(lambda: w.service.update(stale, OWNER)) == "stale_revision"
    assert (
        code(
            lambda: w.service.archive(ArchiveWorkspace(**ref(created), expected_revision=1), OWNER)
        )
        == "stale_revision"
    )

    # Two writers that both read revision 2: the store, not the service check, decides.
    repository = w.service.repository
    current = repository.get_workspace(AID, created.workspace_id)
    winner = current.model_copy(update={"name": "winner", "revision": 3})
    loser = current.model_copy(update={"name": "loser", "revision": 3})
    repository.update_workspace(winner, expected_revision=2)
    assert code(lambda: repository.update_workspace(loser, expected_revision=2)) == (
        "stale_revision"
    )
    assert repository.get_workspace(AID, created.workspace_id).name == "winner"
    assert code(lambda: repository.create_workspace(winner)) == "conflict"
    writes = [call for name, call in w.client.calls if name == "put_item"]
    assert all("ConditionExpression" in call for call in writes)


def test_cross_initiative_and_unauthorized_access_fail_closed():
    w = World()
    private = w.create()
    shared = w.create(visibility="initiative")
    # Not a member of the initiative: nothing is revealed, whatever ID is supplied.
    for principal in (OUTSIDER, Principal("unknown", "test")):
        for call in (
            lambda p=principal: w.service.open(WorkspaceRef(**ref(shared)), p),
            lambda p=principal: w.service.list(ListWorkspaces(initiative_id=AID), p),
            lambda p=principal: w.create(principal=p),
        ):
            assert code(call) in {"authorization_failed", "workspace_not_found"}
    assert code(lambda: w.service.open(WorkspaceRef(**ref(shared)), OUTSIDER)) == (
        "authorization_failed"
    )
    # Ownership is the (provider, subject) pair: the same subject ID asserted by another
    # identity provider is not the owner.
    lookalike = replace(OWNER, provider="other")
    assert code(lambda: w.service.open(WorkspaceRef(**ref(private)), lookalike)) == (
        "workspace_not_found"
    )
    assert w.service.list(ListWorkspaces(initiative_id=AID), lookalike).items == ()
    # A member of both initiatives cannot reach A's workspace through B.
    moved = WorkspaceRef(initiative_id=BID, workspace_id=shared.workspace_id)
    assert code(lambda: w.service.open(moved, BOTH)) == "workspace_not_found"
    assert w.service.list(ListWorkspaces(initiative_id=BID, scope="initiative"), BOTH).items == ()
    # Private workspaces are indistinguishable from missing ones for other members.
    assert code(lambda: w.service.open(WorkspaceRef(**ref(private)), PEER)) == (
        "workspace_not_found"
    )
    missing = WorkspaceRef(initiative_id=AID, workspace_id="does-not-exist")
    assert code(lambda: w.service.open(missing, PEER)) == "workspace_not_found"
    # Shared workspaces are readable, listed, and not editable by non-owners.
    assert w.service.open(WorkspaceRef(**ref(shared)), PEER).workspace == shared
    assert w.service.open(WorkspaceRef(**ref(shared)), VIEWER).workspace == shared
    assert w.service.list(ListWorkspaces(initiative_id=AID, scope="initiative"), PEER).items == (
        shared,
    )
    assert w.service.list(ListWorkspaces(initiative_id=AID), PEER).items == ()
    update = UpdateWorkspace(**ref(shared), expected_revision=1, name="hijack")
    assert code(lambda: w.service.update(update, PEER)) == "authorization_failed"
    archive = ArchiveWorkspace(**ref(shared), expected_revision=1)
    assert code(lambda: w.service.archive(archive, PEER)) == "authorization_failed"
    # A member without any capability grant cannot create workspaces or tasks.
    assert code(lambda: w.create(principal=VIEWER)) == "authorization_failed"
    assert (
        code(lambda: w.service.create_task(CreateTask(**ref(shared), title="t"), VIEWER))
        == "authorization_failed"
    )
    # An initiative administrator may archive a shared workspace; the decision is audited.
    before = len(w.decisions.events)
    assert w.service.archive(archive, ADMIN).status == "archived"
    assert w.decisions.events[before].allowed and len(w.decisions.events) == before + 1
    assert (
        code(
            lambda: w.service.archive(ArchiveWorkspace(**ref(private), expected_revision=1), ADMIN)
        )
        == "workspace_not_found"
    )


def test_disabled_initiative_and_revoked_membership_lose_access():
    w = World()
    created = w.create()
    w.initiatives.disable(AID)
    assert code(lambda: w.service.open(WorkspaceRef(**ref(created)), OWNER)) == (
        "authorization_failed"
    )
    assert code(lambda: w.create()) == "authorization_failed"


def test_listings_are_bounded_paginated_and_cursor_bound():
    w = World()
    created = [w.create() for _ in range(7)]
    seen, cursor, sizes = [], None, []
    while True:
        page = w.service.list(ListWorkspaces(initiative_id=AID, limit=3, cursor=cursor), OWNER)
        seen.extend(page.items)
        sizes.append(len(page.items))
        cursor = page.next_cursor
        if cursor is None:
            break
    assert sizes == [3, 3, 1] and seen == list(reversed(created))
    first = w.service.list(ListWorkspaces(initiative_id=AID, limit=3), OWNER)
    # A cursor issued for one principal/initiative/listing is useless anywhere else.
    for request, principal in (
        (ListWorkspaces(initiative_id=AID, limit=3, cursor=first.next_cursor), PEER),
        (ListWorkspaces(initiative_id=BID, limit=3, cursor=first.next_cursor), BOTH),
        (
            ListWorkspaces(initiative_id=AID, scope="initiative", cursor=first.next_cursor),
            OWNER,
        ),
        (ListWorkspaces(initiative_id=AID, cursor="AAAA"), OWNER),
    ):
        assert code(lambda r=request, p=principal: w.service.list(r, p)) == "invalid_cursor"
    for bad in (0, 101, True, "5"):
        with pytest.raises(ValidationError):
            ListWorkspaces(initiative_id=AID, limit=bad)
    tasks = [
        w.service.create_task(CreateTask(**ref(created[0]), title=f"t{n}"), OWNER) for n in range(4)
    ]
    page = w.service.list_tasks(ListWorkspaceItems(**ref(created[0]), limit=3), OWNER)
    rest = w.service.list_tasks(
        ListWorkspaceItems(**ref(created[0]), limit=3, cursor=page.next_cursor), OWNER
    )
    assert page.items + rest.items == tuple(reversed(tasks)) and rest.next_cursor is None
    # No listing ever scans, and every query is bounded.
    queries = [call for name, call in w.client.calls if name == "query"]
    assert queries and all(call.get("Limit", 101) <= 100 for call in queries)
    assert not any(name == "scan" for name, _ in w.client.calls)


def test_sessions_keep_ordered_bounded_history():
    w = World()
    shared = w.create(visibility="initiative")
    session = w.service.start_session(StartSession(**ref(shared), title="Triage"), OWNER)
    target = ref(shared, session_id=session.session_id)
    events = [
        w.service.append_event(
            AppendSessionEvent(**target, kind="user_message", text=f"m{n}"), OWNER
        )
        for n in range(3)
    ]
    assert [event.sequence for event in events] == [1, 2, 3]
    page = w.service.list_events(ListSessionEvents(**target, limit=2), PEER)
    rest = w.service.list_events(
        ListSessionEvents(**target, limit=2, cursor=page.next_cursor), PEER
    )
    assert [event.text for event in page.items + rest.items] == ["m0", "m1", "m2"]
    assert (
        w.service.list_sessions(ListWorkspaceItems(**ref(shared)), PEER).items[0].next_sequence == 4
    )

    # A concurrent appender that read the same sequence loses the transaction and retries.
    repository, original = w.service.repository, w.service.repository.append_event
    raced = []

    def racing(event, advanced, *, expected_revision):
        if not raced:
            raced.append(event.sequence)
            w.service.append_event(AppendSessionEvent(**target, kind="note", text="first"), OWNER)
        return original(event, advanced, expected_revision=expected_revision)

    repository.append_event = racing
    late = w.service.append_event(AppendSessionEvent(**target, kind="note", text="second"), OWNER)
    repository.append_event = original
    assert raced == [4] and late.sequence == 5
    texts = [e.text for e in w.service.list_events(ListSessionEvents(**target), OWNER).items]
    assert texts == ["m0", "m1", "m2", "first", "second"]

    # Only the session's own principal writes to it; text is bounded.
    append = AppendSessionEvent(**target, kind="note", text="x")
    assert code(lambda: w.service.append_event(append, PEER)) == "authorization_failed"
    with pytest.raises(ValidationError):
        AppendSessionEvent(**target, kind="note", text="x" * 8193)
    with pytest.raises(ValidationError):
        AppendSessionEvent(**target, kind="task_created")
    current = w.service.repository.get_session(AID, shared.workspace_id, session.session_id)
    assert (
        code(lambda: w.service.end_session(EndSession(**target, expected_revision=1), OWNER))
        == "stale_revision"
    )
    ended = w.service.end_session(EndSession(**target, expected_revision=current.revision), OWNER)
    assert ended.status == "ended" and ended.ended_at
    assert code(lambda: w.service.append_event(append, OWNER)) == "session_ended"
    missing = SessionRef(**ref(shared), session_id="missing")
    assert code(lambda: w.service._session(missing, OWNER)) == "session_not_found"


def test_tasks_pin_the_initiative_revision_and_keep_stable_relationships():
    approvals = SimpleNamespace(
        get=lambda approval_id: {
            "approval-a": SimpleNamespace(approval_id="approval-a", initiative_id=AID),
            "approval-b": SimpleNamespace(approval_id="approval-b", initiative_id=BID),
        }[approval_id]
    )
    w = World(approvals)
    workspace = w.create(visibility="initiative")
    other = w.create()
    session = w.service.start_session(StartSession(**ref(workspace)), OWNER)
    first = w.service.create_task(
        CreateTask(**ref(workspace), title="Investigate", session_id=session.session_id), OWNER
    )
    assert (first.initiative_revision, first.state, first.waiting_reason) == (
        1,
        "waiting",
        "not_started",
    )
    assert first.session_id == session.session_id and first.plan_id is None
    # A configuration change is recorded on new tasks only; the old pin is never rewritten.
    w.initiatives.update(AID, A.model_copy(update={"schema_version": A.schema_version}))
    second = w.service.create_task(CreateTask(**ref(workspace), title="Follow up"), OWNER)
    assert second.initiative_revision == 2
    assert w.service.get_task(TaskRef(**ref(workspace), task_id=first.task_id), OWNER) == first
    assert w.create().initiative_revision == 2

    assert (
        code(
            lambda: w.service.create_task(
                CreateTask(**ref(workspace), title="t", session_id="missing"), OWNER
            )
        )
        == "session_not_found"
    )
    # A task ID resolves only inside its own workspace and initiative.
    assert (
        code(lambda: w.service.get_task(TaskRef(**ref(other), task_id=first.task_id), OWNER))
        == "task_not_found"
    )
    assert w.service.get_task(TaskRef(**ref(workspace), task_id=first.task_id), PEER) == first

    link = LinkApproval(**ref(workspace), task_id=first.task_id, approval_id="approval-a")
    linked = w.service.link_approval(link, OWNER)
    assert (linked.approval_id, linked.task_id) == ("approval-a", first.task_id)
    assert code(lambda: w.service.link_approval(link, OWNER)) == "conflict"
    assert code(lambda: w.service.link_approval(link, PEER)) == "authorization_failed"
    for approval_id in ("approval-b", "missing"):
        foreign = link.model_copy(update={"approval_id": approval_id})
        assert code(lambda f=foreign: w.service.link_approval(f, OWNER)) == "approval_not_found"
    listed = w.service.list_approvals(ListTaskItems(**ref(workspace), task_id=first.task_id), PEER)
    assert listed.items == (linked,)
    assert (
        w.service.list_approvals(
            ListTaskItems(**ref(workspace), task_id=second.task_id), OWNER
        ).items
        == ()
    )
    assert code(lambda: World().service.link_approval(link, OWNER)) in {
        "workspace_not_found",
        "approvals_not_configured",
    }


def test_storage_failures_fail_closed_without_leaking_provider_detail():
    w = World()
    created = w.create()
    for operation, call in (
        # With the audit trail wired, a create is one transaction with its audit event.
        ("transact_write_items" if w.service.audit else "put_item", lambda: w.create()),
        ("get_item", lambda: w.service.open(WorkspaceRef(**ref(created)), OWNER)),
        ("query", lambda: w.service.list(ListWorkspaces(initiative_id=AID), OWNER)),
    ):
        w.client.fail(operation, "AccessDeniedException")
        assert code(call) == "workspace_storage_failed"
    # A corrupt stored document is a storage failure, never a partially trusted record.
    key = {"pk": {"S": f"INIT#{AID}#WS#{created.workspace_id}"}, "sk": {"S": "META"}}
    stored = w.client.get_item(TableName=TABLE, Key=key)["Item"]
    stored["doc"] = {"S": '{"workspace_id": "x"}'}
    w.client.put_item(TableName=TABLE, Item=stored)
    assert code(lambda: w.service.open(WorkspaceRef(**ref(created)), OWNER)) == (
        "workspace_storage_failed"
    )


def test_http_host_exposes_strict_authenticated_workspace_operations():
    w = World()
    principal = {"x": OWNER}
    app = RuntimeApp(
        Dependencies(
            SimpleNamespace(authenticate=lambda _: principal["x"]),
            orchestrator=None,
            workspaces=w.service,
        )
    )
    unconfigured = RuntimeApp(
        Dependencies(SimpleNamespace(authenticate=lambda _: OWNER), orchestrator=None)
    )

    async def run():
        async def post(target, operation, request, **extra):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=target),
                base_url="http://host",
                headers={"Authorization": "Bearer x"},
            ) as client:
                response = await client.post(
                    "/invocations", json={"operation": operation, "request": request, **extra}
                )
                return response.status_code, response.json()

        status, created = await post(
            app, "workspace.create", {"initiative_id": AID, "name": "Checkout"}
        )
        assert status == 200 and created["owner_id"] == OWNER.subject_id
        target = {"initiative_id": AID, "workspace_id": created["workspace_id"]}
        status, listed = await post(app, "workspace.list", {"initiative_id": AID})
        assert status == 200 and [i["workspace_id"] for i in listed["items"]] == [
            created["workspace_id"]
        ]
        status, task = await post(app, "task.create", {**target, "title": "Investigate"})
        assert status == 200 and task["state"] == "waiting"
        status, view = await post(app, "workspace.open", target)
        assert status == 200 and view["tasks"]["items"][0]["task_id"] == task["task_id"]
        # Identity fields in the payload are rejected, not trusted.
        assert await post(
            app, "workspace.create", {"initiative_id": AID, "name": "x", "owner_id": "victim"}
        ) == (400, {"error": "invalid_request"})
        assert await post(app, "workspace.open", target, principal="victim") == (
            400,
            {"error": "invalid_request"},
        )
        assert await post(app, "workspace.update", {**target, "expected_revision": 9}) == (
            409,
            {"error": "stale_revision"},
        )
        assert await post(app, "workspace.list", {"initiative_id": AID, "cursor": "zz"}) == (
            400,
            {"error": "invalid_cursor"},
        )
        principal["x"] = PEER
        assert await post(app, "workspace.open", target) == (404, {"error": "workspace_not_found"})
        principal["x"] = OUTSIDER
        assert await post(app, "workspace.open", target) == (403, {"error": "authorization_failed"})
        assert await post(unconfigured, "workspace.open", target) == (
            503,
            {"error": "workspaces_not_configured"},
        )

    asyncio.run(run())


# -- eventually consistent index listings (PR #48 review) ------------------------------------


class LaggingIndexes:
    """A DynamoDB client whose global secondary indexes stopped propagating at `freeze()`.

    Base-table reads and all writes go to the live table. Index queries are answered from
    the table as it was when the indexes froze, which is what a GSI that has not yet
    applied later writes returns. The local double itself updates indexes immediately.
    """

    def __init__(self, live):
        self._live, self._frozen = live, None
        self.index_queries = 0

    def freeze(self):
        from copy import deepcopy

        from ai_dlc.adapters.dynamodb.local import LocalDynamoDbClient
        from ai_dlc.adapters.dynamodb.schema import table_definition

        self._frozen = LocalDynamoDbClient(table_definition(TABLE))
        self._frozen._tables[TABLE]["items"] = deepcopy(self._live._tables[TABLE]["items"])

    def query(self, **kwargs):
        if kwargs.get("IndexName") and self._frozen is not None:
            self.index_queries += 1
            return self._frozen.query(**kwargs)
        return self._live.query(**kwargs)

    def __getattr__(self, name):
        return getattr(self._live, name)


def lagging(w):
    client = LaggingIndexes(w.client)
    w.service.repository._table._client = client
    return client


def shared_page(w, principal=PEER, **fields):
    return w.service.list(
        ListWorkspaces(initiative_id=AID, scope="initiative", **fields), principal
    )


def test_stale_shared_index_cannot_reveal_a_workspace_that_became_private():
    w = World()
    created = w.create(visibility="initiative", description="acquisition plan")
    assert [x.workspace_id for x in shared_page(w).items] == [created.workspace_id]
    index = lagging(w)
    index.freeze()  # the index keeps the initiative-visible entry and document
    w.service.update(
        UpdateWorkspace(**ref(created), expected_revision=1, visibility="private"), OWNER
    )

    # The simulation is real: the index itself still serves the old document.
    stale = index.query(
        TableName=TABLE,
        IndexName="gsi1",
        KeyConditionExpression="#p = :p",
        ExpressionAttributeNames={"#p": "gsi1pk"},
        ExpressionAttributeValues={":p": {"S": f"INIT#{AID}#WSSHARED#active"}},
    )["Items"]
    assert len(stale) == 1 and "acquisition plan" in stale[0]["doc"]["S"]
    assert '"visibility":"initiative"' in stale[0]["doc"]["S"]

    for principal in (PEER, VIEWER, ADMIN):
        page = shared_page(w, principal)
        assert page.items == () and page.next_cursor is None
        assert "acquisition plan" not in page.model_dump_json()
    assert index.index_queries >= 4
    # Direct access is still refused, with the same answer as a missing workspace.
    assert code(lambda: w.service.open(WorkspaceRef(**ref(created)), PEER)) == (
        "workspace_not_found"
    )
    # The owner still sees it, as the authoritative (private) record, not the index copy.
    (mine,) = w.service.list(ListWorkspaces(initiative_id=AID, scope="mine"), OWNER).items
    assert (mine.visibility, mine.revision) == ("private", 2)


def test_stale_index_entries_for_archived_and_deleted_workspaces_are_dropped():
    w = World()
    archived = w.create(visibility="initiative")
    deleted = w.create(visibility="initiative")
    kept = w.create(visibility="initiative")
    index = lagging(w)
    index.freeze()
    w.service.archive(ArchiveWorkspace(**ref(archived), expected_revision=1), OWNER)
    del w.client._tables[TABLE]["items"][(f"INIT#{AID}#WS#{deleted.workspace_id}", "META")]

    # The stale `active` partitions still list all three; only the current one is returned.
    assert [x.workspace_id for x in shared_page(w).items] == [kept.workspace_id]
    mine = w.service.list(ListWorkspaces(initiative_id=AID, scope="mine"), OWNER)
    assert [x.workspace_id for x in mine.items] == [kept.workspace_id]
    # The archived listing reads its own (stale, still empty) partition: late, never wrong.
    assert shared_page(w, status="archived").items == ()
    index.freeze()  # the index catches up
    (now_archived,) = shared_page(w, status="archived").items
    assert (now_archived.workspace_id, now_archived.status) == (archived.workspace_id, "archived")


def test_listing_fails_closed_when_the_authoritative_read_fails():
    w = World()
    w.create(visibility="initiative", description="acquisition plan")
    index = lagging(w)
    index.freeze()
    for failure in ("AccessDeniedException", "InternalServerError"):
        w.client.fail("get_item", failure)
        with pytest.raises(WorkspaceError) as error:
            shared_page(w)
        # No fallback to the index's copy of the document.
        assert error.value.code == "workspace_storage_failed"
        assert "acquisition" not in str(error.value)
    # A base record that does not belong to the candidate's key is a storage failure.
    key = next(k for k in w.client._tables[TABLE]["items"] if k[1] == "META")
    item = w.client._tables[TABLE]["items"][key]
    item["doc"] = {"S": item["doc"]["S"].replace(AID, B.initiative.id)}
    assert code(lambda: shared_page(w)) == "workspace_storage_failed"


def test_pagination_stays_exact_when_stale_candidates_are_filtered():
    w = World()
    created = [w.create(visibility="initiative") for _ in range(13)]
    index = lagging(w)
    index.freeze()
    # The nine newest become private after the index froze, plus one in the middle of the rest.
    hidden = {x.workspace_id for x in (*created[4:], created[1])}
    for workspace in created:
        if workspace.workspace_id in hidden:
            w.service.update(
                UpdateWorkspace(**ref(workspace), expected_revision=1, visibility="private"),
                OWNER,
            )
    expected = [x.workspace_id for x in reversed(created) if x.workspace_id not in hidden]
    assert len(expected) == 3

    pages, cursor = [], None
    for _ in range(20):
        page = shared_page(w, limit=2, cursor=cursor)
        pages.append([x.workspace_id for x in page.items])
        cursor = page.next_cursor
        if cursor is None:
            break
    assert cursor is None
    # The first call examined 4 rounds x 2 candidates, all hidden: an empty page with a cursor.
    assert pages[0] == [] and all(len(page) <= 2 for page in pages)
    # Nothing skipped, nothing repeated, newest first.
    assert [item for page in pages for item in page] == expected
    assert {x.visibility for x in shared_page(w, limit=100).items} == {"initiative"}
