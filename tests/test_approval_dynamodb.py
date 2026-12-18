"""The DynamoDB approval repository against the in-process DynamoDB double: the same
observable behaviour as the in-memory repository, shared by every repository instance."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from threading import Barrier, Thread

import pytest
import test_approval as approval_suite
from test_approval import APPROVER, PROFILE, REQUESTER, git_request, pending, setup

from ai_dlc.adapters.approval import InMemoryApprovalRepository
from ai_dlc.adapters.approval.dynamodb import (
    ApprovalRecordTooLargeError,
    DynamoDbApprovalRepository,
)
from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.local import LocalDynamoDbClient
from ai_dlc.adapters.dynamodb.schema import table_definition
from ai_dlc.adapters.dynamodb.table import StoreUnavailable
from ai_dlc.application.approval import (
    ApprovalAuditEvent,
    ApprovalConflictError,
    ApprovalInvalidTransitionError,
    ApprovalNotFoundError,
    ApprovalPersistenceError,
    ApprovalRecord,
    ApprovalStatus,
)
from ai_dlc.application.authorization import JiraProjectTarget
from ai_dlc.application.tool_policy import (
    GitOperation,
    GitTarget,
    JiraOperation,
    ServiceNowOperation,
    ServiceNowTarget,
)
from ai_dlc.application.tool_policy.operations import operation_risk, tool_kind

TABLE = "aidlc-operational-test"
NOW = datetime(2026, 10, 6, 18, tzinfo=UTC)
ALPHA, BETA = "alpha", "beta"


def new_client():
    return LocalDynamoDbClient(table_definition(TABLE))


def repository(client=None):
    return DynamoDbApprovalRepository(client or new_client(), TABLE)


def record(
    approval_id="approval-1",
    *,
    key=None,
    initiative=ALPHA,
    principal="requester",
    operation=GitOperation.PUSH,
    target=None,
    revision=3,
    at=NOW,
):
    return ApprovalRecord(
        approval_id=approval_id,
        request_key=key or f"key-{approval_id}",
        version=1,
        status=ApprovalStatus.PENDING,
        principal_id=principal,
        initiative_id=initiative,
        tool=tool_kind(operation),
        operation=operation,
        risk=operation_risk(operation),
        target=target or GitTarget("travel-api", "feature/test"),
        base_decision_id=f"base-{approval_id}",
        tool_policy_decision_id=f"policy-{approval_id}",
        initiative_revision=revision,
        requested_at=at,
    )


def create(repo, new):
    event = ApprovalAuditEvent.for_transition(f"event-{new.approval_id}-1", None, new)
    return repo.commit(new, event, expected_version=None)


def decide(repo, current, status=ApprovalStatus.APPROVED, approver="approver", at=None):
    after = current.decided(status, approver, at or NOW + timedelta(minutes=5))
    event = ApprovalAuditEvent.for_transition(f"event-{after.approval_id}-2", current, after)
    return repo.commit(after, event, expected_version=current.version)


def items(client):
    return dict(client._tables[TABLE]["items"])


def stored(client, pk, sk):
    return client.get_item(TableName=TABLE, Key={"pk": {"S": pk}, "sk": {"S": sk}})["Item"]


def overwrite(client, item, **attributes):
    client.put_item(TableName=TABLE, Item={**item, **attributes})


def rewrite_doc(client, item, **changes):
    document = {**json.loads(item["doc"]["S"]), **changes}
    overwrite(client, item, doc={"S": json.dumps(document, sort_keys=True, separators=(",", ":"))})


# -- round trip -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "operation, target",
    [
        (GitOperation.PUSH, GitTarget("travel-api", "feature/test")),
        (GitOperation.PUSH, GitTarget("travel-api")),
        (JiraOperation.ADD_COMMENT, JiraProjectTarget("TRAVEL")),
        (next(iter(ServiceNowOperation)), ServiceNowTarget("travel")),
    ],
)
@pytest.mark.parametrize("revision", [None, 12])
def test_records_and_events_round_trip_exactly(operation, target, revision):
    client = new_client()
    offset = timezone(timedelta(hours=5, minutes=30))
    first = record(
        operation=operation,
        target=target,
        revision=revision,
        at=datetime(2026, 10, 6, 23, 30, 0, 123456, tzinfo=offset),
    )
    assert create(repository(client), first) == first
    reader = repository(client)
    assert reader.get(first.approval_id) == first
    assert reader.get(first.approval_id).requested_at.utcoffset() == offset.utcoffset(None)
    assert reader.get_by_request_key(first.request_key) == first
    second = decide(repository(client), first, ApprovalStatus.REJECTED)
    assert reader.get(first.approval_id) == second
    assert reader.get_by_request_key(first.request_key) == second
    assert reader.history(first.approval_id) == (first, second)
    assert reader.audit_events(first.approval_id) == (
        ApprovalAuditEvent.for_transition("event-approval-1-1", None, first),
        ApprovalAuditEvent.for_transition("event-approval-1-2", first, second),
    )


def test_unknown_ids_behave_like_the_in_memory_repository():
    for repo in (repository(), InMemoryApprovalRepository()):
        for approval_id in ("missing", "", "has#hash", "x" * 5000):
            for read in (repo.get, repo.history, repo.audit_events):
                with pytest.raises(ApprovalNotFoundError):
                    read(approval_id)
        for value in ("missing", "", "a#b", "x" * 5000):
            assert repo.get_by_request_key(value) is None
            assert repo.list_pending(value) == ()
            assert repo.list_requested_by(value) == ()
            assert repo.list_decided_by(value) == ()


def test_free_form_identifiers_cannot_forge_another_key():
    client = new_client()
    repo = repository(client)
    odd = create(repo, record("a#b%23c", key="k#1", principal="user#1#TOOLAPPROVALS"))
    plain = create(repo, record("a", key="k", principal="user"))
    assert repo.get("a#b%23c") == odd and repo.get("a") == plain
    assert repo.get_by_request_key("k#1") == odd
    assert repo.list_requested_by("user#1#TOOLAPPROVALS") == (odd,)
    assert repo.list_requested_by("user") == (plain,)
    assert repo.list_requested_by("user#1") == ()
    with pytest.raises(ApprovalNotFoundError):
        repo.get("a#b")
    assert all(pk.startswith(("INIT#alpha#", "PLATFORM#")) for pk, _ in items(client))


# -- compare-and-swap -----------------------------------------------------------------------


def test_commit_conflicts_match_the_in_memory_repository_and_change_nothing():
    for client, repo in ((None, InMemoryApprovalRepository()), (c := new_client(), repository(c))):
        first = create(repo, record())
        before = items(client) if client else None
        approved = first.decided(ApprovalStatus.APPROVED, "approver", NOW)
        good = ApprovalAuditEvent.for_transition("e2", first, approved)

        def conflict(new, event, expected, repo=repo):
            with pytest.raises(ApprovalConflictError):
                repo.commit(new, event, expected_version=expected)

        # create: existing ID, wrong first version, unknown approval on update
        conflict(first, ApprovalAuditEvent.for_transition("e", None, first), None)
        conflict(approved, good, None)
        other = record("approval-2")
        other_approved = other.decided(ApprovalStatus.APPROVED, "approver", NOW)
        conflict(other_approved, ApprovalAuditEvent.for_transition("e", other, other_approved), 1)
        # update: stale version, wrong next version, changed request key, changed content
        conflict(approved, good, 2)
        conflict(approved, good, 0)
        conflict(replace(approved, version=3), good, 1)
        conflict(replace(approved, request_key="another"), good, 1)
        conflict(replace(approved, base_decision_id="forged"), good, 1)
        conflict(replace(approved, initiative_id=BETA), good, 1)
        conflict(replace(approved, principal_id="someone-else"), good, 1)
        # a conflict is reported before a mismatched audit event is
        conflict(approved, replace(good, requester_id="forged"), 7)
        with pytest.raises(ValueError, match="approval audit event does not match transition"):
            repo.commit(approved, replace(good, requester_id="forged"), expected_version=1)
        with pytest.raises(ValueError, match="approval audit event does not match transition"):
            repo.commit(other, good, expected_version=None)
        if client:
            assert items(client) == before
        assert repo.get(first.approval_id) == first
        assert repo.history(first.approval_id) == (first,)
        assert len(repo.audit_events(first.approval_id)) == 1
        assert repo.list_pending(ALPHA) == (first,)
        assert repo.list_decided_by("approver") == ()

        assert repo.commit(approved, good, expected_version=1) == approved
        # terminal: no further transition, even with the right version
        conflict(approved, good, 1)
        conflict(replace(approved, version=3, status=ApprovalStatus.REJECTED), good, 2)
        assert repo.history(first.approval_id) == (first, approved)


def test_a_request_key_belongs_to_one_approval():
    for client, repo in ((None, InMemoryApprovalRepository()), (c := new_client(), repository(c))):
        first = create(repo, record("approval-1", key="shared"))
        before = items(client) if client else None
        for initiative in (ALPHA, BETA):
            with pytest.raises(ApprovalConflictError):
                create(repo, record("approval-2", key="shared", initiative=initiative))
        if client:
            assert items(client) == before
        assert repo.get_by_request_key("shared") == first
        with pytest.raises(ApprovalNotFoundError):
            repo.get("approval-2")
        assert repo.list_pending(BETA) == ()
        assert repo.list_requested_by("requester") == (first,)


class Racing(LocalDynamoDbClient):
    """Runs a competing writer after this writer's reads and before its transaction."""

    def __init__(self, *definitions):
        super().__init__(*definitions)
        self.before_transaction = None

    def transact_write_items(self, **kwargs):
        competitor, self.before_transaction = self.before_transaction, None
        if competitor:
            competitor()
        return super().transact_write_items(**kwargs)


def test_transaction_conditions_reject_a_writer_that_lost_the_race_after_its_reads():
    client = Racing(table_definition(TABLE))
    first = create(repository(client), record())

    client.before_transaction = lambda: decide(
        repository(client), first, ApprovalStatus.REJECTED, "approver-b"
    )
    with pytest.raises(ApprovalConflictError):
        decide(repository(client), first, ApprovalStatus.APPROVED, "approver-a")
    winner = repository(client).get(first.approval_id)
    assert (winner.status, winner.decided_by) == (ApprovalStatus.REJECTED, "approver-b")
    assert repository(client).history(first.approval_id) == (first, winner)
    assert repository(client).list_decided_by("approver-a") == ()
    assert repository(client).list_decided_by("approver-b") == (winner,)

    # the same race on creation: same approval ID, then same request key
    client.before_transaction = lambda: create(repository(client), record("approval-2"))
    with pytest.raises(ApprovalConflictError):
        create(repository(client), record("approval-2", key="another-key"))
    assert repository(client).get_by_request_key("another-key") is None
    client.before_transaction = lambda: create(repository(client), record("approval-3", key="k"))
    with pytest.raises(ApprovalConflictError):
        create(repository(client), record("approval-4", key="k", initiative=BETA))
    assert repository(client).get_by_request_key("k").approval_id == "approval-3"
    assert repository(client).list_pending(BETA) == ()
    with pytest.raises(ApprovalNotFoundError):
        repository(client).get("approval-4")


@pytest.mark.parametrize("attempt", range(5))
def test_concurrent_double_decision_has_exactly_one_winner(attempt):
    client = new_client()
    first = create(repository(client), record())
    deciders = [
        ("approver-a", ApprovalStatus.APPROVED),
        ("approver-b", ApprovalStatus.REJECTED),
        ("approver-c", ApprovalStatus.APPROVED),
        ("approver-d", ApprovalStatus.REJECTED),
    ]
    barrier, outcomes = Barrier(len(deciders)), {}

    def run(approver, status):
        repo = repository(client)
        barrier.wait()
        try:
            outcomes[approver] = decide(repo, first, status, approver)
        except Exception as error:
            outcomes[approver] = error

    threads = [Thread(target=run, args=decider) for decider in deciders]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = {name: out for name, out in outcomes.items() if isinstance(out, ApprovalRecord)}
    losers = [out for out in outcomes.values() if not isinstance(out, ApprovalRecord)]
    assert len(winners) == 1 and len(losers) == len(deciders) - 1
    assert all(type(error) is ApprovalConflictError for error in losers)
    ((name, won),) = winners.items()
    reader = repository(client)
    assert reader.get(first.approval_id) == won and won.decided_by == name
    assert reader.history(first.approval_id) == (first, won)
    assert [event.approver_id for event in reader.audit_events(first.approval_id)] == [None, name]
    assert reader.list_pending(ALPHA) == ()
    for approver, _ in deciders:
        assert reader.list_decided_by(approver) == ((won,) if approver == name else ())


def test_concurrent_requests_with_one_key_create_one_approval():
    client = new_client()
    barrier, outcomes = Barrier(4), []

    def run(index):
        repo = repository(client)
        barrier.wait()
        try:
            outcomes.append(create(repo, record(f"approval-{index}", key="shared")))
        except ApprovalConflictError as error:
            outcomes.append(error)

    threads = [Thread(target=run, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    created = [out for out in outcomes if isinstance(out, ApprovalRecord)]
    assert len(created) == 1 and len(outcomes) == 4
    assert repository(client).list_pending(ALPHA) == tuple(created)
    assert repository(client).get_by_request_key("shared") == created[0]


def test_a_store_failure_writes_nothing_and_is_not_reported_as_success():
    client = new_client()
    repo = repository(client)
    first = create(repo, record())
    before = items(client)
    client.fail("transact_write_items")
    with pytest.raises(StoreUnavailable):
        decide(repo, first)
    client.fail("transact_write_items", "TransactionCanceledException")
    with pytest.raises(StoreUnavailable):
        decide(repo, first)
    client.fail("get_item")
    with pytest.raises(StoreUnavailable):
        repo.get(first.approval_id)
    client.fail("query")
    with pytest.raises(StoreUnavailable):
        repo.list_pending(ALPHA)
    assert items(client) == before
    assert decide(repo, first).approval_gate_satisfied


# -- history, audit and lists ---------------------------------------------------------------


def test_history_and_audit_are_in_commit_order_per_approval():
    client = new_client()
    repo = repository(client)
    late = create(repo, record("approval-b", at=NOW + timedelta(days=1)))
    early = create(repo, record("approval-a", at=NOW))
    # decided "before" it was requested on the clock: order is by version, never by time
    late_done = decide(repo, late, ApprovalStatus.REJECTED, at=NOW - timedelta(days=30))
    early_done = decide(repo, early, at=NOW + timedelta(days=2))
    reader = repository(client)
    assert reader.history("approval-b") == (late, late_done)
    assert reader.history("approval-a") == (early, early_done)
    assert [
        (event.event_id, event.from_status, event.to_status)
        for event in reader.audit_events("approval-b")
    ] == [
        ("event-approval-b-1", None, ApprovalStatus.PENDING),
        ("event-approval-b-2", ApprovalStatus.PENDING, ApprovalStatus.REJECTED),
    ]
    assert [event.approval_id for event in reader.audit_events("approval-a")] == ["approval-a"] * 2


def test_list_methods_match_the_in_memory_repository():
    client = new_client()
    durable, memory = repository(client), InMemoryApprovalRepository()
    for repo in (durable, memory):
        made = {
            name: create(repo, record(name, initiative=initiative, principal=principal))
            for name, initiative, principal in (
                ("b-2", ALPHA, "ana"),
                ("a-1", ALPHA, "ben"),
                ("Z-9", ALPHA, "ana"),
                ("c%3", ALPHA, "ana"),
                ("c#3", BETA, "ana"),
                ("d-4", BETA, "ben"),
            )
        }
        decide(repo, made["b-2"], ApprovalStatus.APPROVED, "cy")
        decide(repo, made["c#3"], ApprovalStatus.REJECTED, "cy")
        decide(repo, made["a-1"], ApprovalStatus.REJECTED, "ana")
    reader = repository(client)
    for value in (ALPHA, BETA, "ana", "ben", "cy", "nobody"):
        assert reader.list_pending(value) == memory.list_pending(value)
        assert reader.list_requested_by(value) == memory.list_requested_by(value)
        assert reader.list_decided_by(value) == memory.list_decided_by(value)
    assert [r.approval_id for r in reader.list_pending(ALPHA)] == ["Z-9", "c%3"]
    assert [r.approval_id for r in reader.list_requested_by("ana")] == ["Z-9", "b-2", "c#3", "c%3"]
    assert [r.status for r in reader.list_requested_by("ana")][1] is ApprovalStatus.APPROVED
    assert [r.approval_id for r in reader.list_decided_by("cy")] == ["b-2", "c#3"]
    assert [r.approval_id for r in reader.list_decided_by("ana")] == ["a-1"]


def test_lists_read_every_page_consistently_and_never_scan():
    client = new_client()
    repo = repository(client)
    branch = "feature/" + "x" * 120
    made = [
        create(
            repo,
            replace(
                record(f"approval-{index:04d}", target=GitTarget("travel-api", branch)),
                base_decision_id="b" * 20_000,
            ),
        )
        for index in range(60)
    ]
    decided = decide(repo, made[0])
    del client.calls[:]
    reader = repository(client)
    assert reader.list_pending(ALPHA) == tuple(made[1:])
    assert len([name for name, _ in client.calls if name == "query"]) > 1
    assert reader.list_requested_by("requester") == (decided, *made[1:])
    assert reader.list_decided_by("approver") == (decided,)
    assert reader.history(decided.approval_id) == (made[0], decided)
    assert len(reader.audit_events(decided.approval_id)) == 2
    assert reader.get_by_request_key(decided.request_key) == decided
    assert {name for name, _ in client.calls} == {"query", "get_item"}
    assert not hasattr(client, "scan")
    for _, call in client.calls:
        assert call["ConsistentRead"] is True and "IndexName" not in call


# -- isolation ------------------------------------------------------------------------------


def test_initiatives_are_isolated_and_content_lives_under_the_initiative():
    client = new_client()
    repo = repository(client)
    alpha = create(repo, record("approval-a", initiative=ALPHA, principal="shared-user"))
    beta = create(repo, record("approval-b", initiative=BETA, principal="shared-user"))
    beta_done = decide(repo, beta, approver="shared-approver")
    assert repo.list_pending(ALPHA) == (alpha,)
    assert repo.list_pending(BETA) == ()
    assert repo.get("approval-a").initiative_id == ALPHA
    assert repo.history("approval-b") == (beta, beta_done)
    assert repo.list_requested_by("shared-user") == (alpha, beta_done)
    assert repo.list_decided_by("shared-approver") == (beta_done,)
    for (pk, _), item in items(client).items():
        owner = keys.partition_initiative(pk)
        if owner is None:
            # platform items are pointers: no approval content
            assert "doc" not in item and "status" not in item
        else:
            assert item["initiative_id"] == {"S": owner}
            assert owner in (ALPHA, BETA)
    assert {keys.partition_initiative(pk) for pk, _ in items(client)} == {None, ALPHA, BETA}


def test_a_pointer_never_returns_another_approvals_data():
    client = new_client()
    repo = repository(client)
    alpha = create(repo, record("approval-a", initiative=ALPHA, principal="ana"))
    beta = decide(repo, create(repo, record("approval-b", initiative=BETA, principal="ben")))
    pointers = [
        (keys.tool_approval_lookup_pk("approval-a"), keys.META, lambda: repo.get("approval-a")),
        (
            keys.principal_tool_approvals_pk("ana"),
            keys.tool_approval_requested_sk("approval-a"),
            lambda: repo.list_requested_by("ana"),
        ),
        (
            keys.principal_tool_approvals_pk("approver"),
            keys.tool_approval_decided_sk("approval-b"),
            lambda: repo.list_decided_by("approver"),
        ),
    ]
    redirects = (
        {"approval_id": {"S": "approval-b"}, "initiative_id": {"S": BETA}},
        {"approval_id": {"S": "approval-b"}},
        {"initiative_id": {"S": BETA}},
        {"initiative_id": {"S": ALPHA}},
        {"initiative_id": {"S": "not a key"}},
        {"approval_id": {"N": "7"}},
    )
    for pk, sk, read in pointers:
        original = stored(client, pk, sk)
        for redirect in redirects:
            if all(original[name] == value for name, value in redirect.items()):
                continue
            overwrite(client, original, **redirect)
            with pytest.raises(StoreUnavailable):
                read()
        overwrite(client, original)
        read()
    # a principal pointer copied under another principal is refused: the record names its own
    requested = stored(
        client,
        keys.principal_tool_approvals_pk("ana"),
        keys.tool_approval_requested_sk("approval-a"),
    )
    overwrite(client, requested, pk={"S": keys.principal_tool_approvals_pk("mallory")})
    with pytest.raises(StoreUnavailable):
        repo.list_requested_by("mallory")
    decided = stored(
        client,
        keys.principal_tool_approvals_pk("approver"),
        keys.tool_approval_decided_sk("approval-b"),
    )
    overwrite(client, decided, pk={"S": keys.principal_tool_approvals_pk("mallory")})
    with pytest.raises(StoreUnavailable):
        repo.list_decided_by("mallory")
    # a request-key pointer that names another key or another approval
    key_pk = keys.tool_approval_request_key_pk(sha256(alpha.request_key.encode()).hexdigest())
    marker = stored(client, key_pk, keys.META)
    for redirect in (
        {"request_key": {"S": beta.request_key}},
        {"approval_id": {"S": "approval-b"}, "initiative_id": {"S": BETA}},
        {"approval_id": {"S": "approval-b"}},
    ):
        overwrite(client, marker, **redirect)
        with pytest.raises(StoreUnavailable):
            repo.get_by_request_key(alpha.request_key)
    overwrite(client, marker)
    assert repo.get_by_request_key(alpha.request_key) == alpha


# -- malformed stored items -----------------------------------------------------------------


def test_malformed_stored_items_fail_closed():
    client = new_client()
    repo = repository(client)
    first = create(repo, record())
    second = decide(repo, first)
    other = create(repo, record("approval-2"))
    partition = keys.tool_approval_pk(ALPHA, first.approval_id)
    snapshot = stored(client, partition, keys.META)
    readers = (
        lambda: repo.get(first.approval_id),
        lambda: repo.get_by_request_key(first.request_key),
        lambda: repo.history(first.approval_id),
        lambda: repo.audit_events(first.approval_id),
        lambda: repo.list_requested_by("requester"),
        lambda: repo.list_decided_by("approver"),
    )

    def refused(read_all=readers):
        for read in read_all:
            with pytest.raises(StoreUnavailable) as raised:
                read()
            assert str(raised.value) == "" and raised.value.__cause__ is None

    document = json.loads(snapshot["doc"]["S"])
    for changes in (
        {"status": "pending"},  # contradicts its version and decision fields
        {"status": "cancelled"},
        {"version": 1},
        {"version": 2.0},
        {"version": "2"},
        {"decided_by": None},
        {"decided_by": 7},
        {"decided_at": "2026-10-06T18:05:00"},  # naive
        {"requested_at": "yesterday"},
        {"operation": JiraOperation.ADD_COMMENT.value},
        {"risk": "none"},
        {"target": {"project_id": "TRAVEL"}},
        {"target": {"repository_id": "travel-api", "branch_name": "../x"}},
        {"target": "travel-api"},
        {"approval_id": "approval-2"},
        {"initiative_id": BETA},
        {"principal_id": ""},
        {"unexpected": "field"},
    ):
        rewrite_doc(client, snapshot, **changes)
        refused()
    for attributes in (
        {"doc": {"S": "not json"}},
        {"doc": {"S": "[]"}},
        {"doc": {"S": json.dumps(document)}},  # same content, not the canonical form
        {"doc": {"S": json.dumps({k: v for k, v in document.items() if k != "risk"})}},
        {"version": {"N": "3"}},
        {"version": {"S": "2"}},
        {"status": {"S": "rejected"}},
    ):
        overwrite(client, snapshot, **attributes)
        refused()
    without_doc = {name: value for name, value in snapshot.items() if name != "doc"}
    client.put_item(TableName=TABLE, Item=without_doc)
    refused()
    # another approval's snapshot copied over this one
    foreign = stored(client, keys.tool_approval_pk(ALPHA, "approval-2"), keys.META)
    overwrite(client, foreign, pk={"S": partition})
    refused()
    overwrite(client, snapshot)
    assert repo.get(first.approval_id) == second

    # history: a tampered version, a version stored under another version's key, a gap
    version_sk = keys.tool_approval_version_sk(1)
    version = stored(client, partition, version_sk)
    history = (lambda: repo.history(first.approval_id),)
    rewrite_doc(client, version, base_decision_id=7)
    refused(history)
    overwrite(client, stored(client, partition, keys.tool_approval_version_sk(2)), sk=version["sk"])
    refused(history)
    client.delete_item(TableName=TABLE, Key={"pk": version["pk"], "sk": version["sk"]})
    refused(history)
    overwrite(client, version)
    assert repo.history(first.approval_id) == (first, second)

    # audit: tampered, mistyped, foreign, missing
    event_item = stored(client, partition, keys.tool_approval_event_sk(2))
    audit = (lambda: repo.audit_events(first.approval_id),)
    for changes in (
        {"to_status": "granted"},
        {"from_status": "none"},
        {"approver_id": 5},
        {"requester_id": None},
        {"event_id": ""},
        {"initiative_revision": "3"},
        {"occurred_at": "2026-10-06T18:05:00"},
        {"approval_id": "approval-2"},
        {"initiative_id": BETA},
        {"target": {"scope_id": "travel"}},
        {"extra": 1},
    ):
        rewrite_doc(client, event_item, **changes)
        refused(audit)
    overwrite(client, event_item, version={"N": "1"})
    refused(audit)
    overwrite(client, event_item, doc={"S": "{"})
    refused(audit)
    client.delete_item(TableName=TABLE, Key={"pk": event_item["pk"], "sk": event_item["sk"]})
    refused(audit)
    overwrite(client, event_item)
    assert len(repo.audit_events(first.approval_id)) == 2

    # pending index: a decided or foreign record in it is refused, never listed as pending
    pending_pk = keys.tool_approvals_pending_pk(ALPHA)
    entry = stored(client, pending_pk, keys.tool_approval_sk("approval-2"))
    listing = (lambda: repo.list_pending(ALPHA),)
    overwrite(client, snapshot, pk=entry["pk"], sk=entry["sk"])
    refused(listing)
    overwrite(client, entry, sk={"S": keys.tool_approval_sk("approval-9")})
    refused(listing)
    client.delete_item(
        TableName=TABLE,
        Key={"pk": entry["pk"], "sk": {"S": keys.tool_approval_sk("approval-9")}},
    )
    overwrite(client, entry, pk={"S": keys.tool_approvals_pending_pk(BETA)})
    with pytest.raises(StoreUnavailable):
        repo.list_pending(BETA)
    rewrite_doc(client, entry, requested_at=5)
    refused(listing)
    overwrite(client, entry)
    assert repo.list_pending(ALPHA) == (other,)

    # a pointer whose record is gone
    client.delete_item(TableName=TABLE, Key={"pk": snapshot["pk"], "sk": snapshot["sk"]})
    refused(readers)
    # a writer cannot build on a store it cannot read
    with pytest.raises(StoreUnavailable):
        decide(repo, first)
    with pytest.raises(StoreUnavailable):
        create(repo, first)


# -- limits ---------------------------------------------------------------------------------


def test_an_oversized_or_unstorable_record_is_refused_without_content_and_writes_nothing():
    client = new_client()
    repo = repository(client)
    secret = "secret-" + "s" * 400_000
    for oversized in (
        record(key=secret),
        replace(record(), base_decision_id=secret),
        record("id-" + "i" * 3000),
        record(principal="p-" + "p" * 3000),
    ):
        with pytest.raises(ApprovalRecordTooLargeError) as raised:
            create(repo, oversized)
        assert isinstance(raised.value, ApprovalPersistenceError)
        assert str(raised.value) == "approval record is too large to store"
        assert raised.value.__cause__ is None
    with pytest.raises(ApprovalPersistenceError) as raised:
        create(repo, record(initiative="not a key"))
    assert str(raised.value) == "approval persistence failed"
    assert items(client) == {}
    assert [name for name, _ in client.calls if name == "transact_write_items"] == []

    first = create(repo, record())
    before = items(client)
    with pytest.raises(ApprovalRecordTooLargeError):
        decide(repo, first, approver="a-" + "a" * 400_000)
    assert items(client) == before and repo.get(first.approval_id) == first
    # long but storable: a request key far beyond the sort-key limit, and a large record
    long_key = create(repo, record("approval-2", key="k" * 100_000))
    assert repo.get_by_request_key("k" * 100_000) == long_key
    large = create(repo, replace(record("approval-3"), base_decision_id="b" * 300_000))
    assert repo.get("approval-3") == large
    assert decide(repo, large) == repo.get("approval-3")


def test_constructor_requires_a_table_name():
    with pytest.raises(ValueError):
        DynamoDbApprovalRepository(new_client(), " ")


# -- the approval service over the durable repository ------------------------------------------


def test_request_decide_and_gate_across_service_instances_sharing_the_table():
    client = new_client()
    requesting, _ = setup(repository(client))
    approving, _ = setup(repository(client))
    executing, executing_repository = setup(repository(client))

    first = pending(requesting)
    assert pending(approving) == first  # idempotent on the request key, from another function
    assert not executing.approval_gate_satisfied(
        first.approval_id, git_request(), profile=PROFILE, initiative_revision=7
    )
    approved = approving.approve(first.approval_id, APPROVER, profile=PROFILE, expected_version=1)
    assert executing.approval_gate_satisfied(
        first.approval_id, git_request(), profile=PROFILE, initiative_revision=7
    )
    assert not executing.approval_gate_satisfied(
        first.approval_id, git_request("main"), profile=PROFILE, initiative_revision=7
    )
    # a replay from yet another instance is idempotent; the opposite decision is refused
    replayed, _ = setup(repository(client))
    assert (
        replayed.approve(first.approval_id, APPROVER, profile=PROFILE, expected_version=1)
        == approved
    )
    with pytest.raises(ApprovalInvalidTransitionError):
        replayed.reject(first.approval_id, APPROVER, profile=PROFILE, expected_version=2)

    second = pending(requesting, git_request("main"), key="request-2")
    rejected = approving.reject(second.approval_id, APPROVER, profile=PROFILE, expected_version=1)
    assert not executing.approval_gate_satisfied(
        second.approval_id, git_request("main"), profile=PROFILE, initiative_revision=7
    )
    with pytest.raises(ApprovalConflictError):
        pending(executing, git_request(), key="request-2")
    assert executing_repository.list_pending(PROFILE.initiative.id) == ()
    assert executing_repository.list_requested_by(REQUESTER.subject_id) == tuple(
        sorted((approved, rejected), key=lambda item: item.approval_id)
    )
    assert executing_repository.list_decided_by(APPROVER.subject_id) == tuple(
        sorted((approved, rejected), key=lambda item: item.approval_id)
    )
    assert executing_repository.history(second.approval_id) == (second, rejected)
    assert [e.to_status for e in executing_repository.audit_events(first.approval_id)] == [
        ApprovalStatus.PENDING,
        ApprovalStatus.APPROVED,
    ]


def test_concurrent_service_decisions_from_two_functions_have_one_outcome():
    client = new_client()
    requesting, _ = setup(repository(client))
    first = pending(requesting)
    barrier, outcomes = Barrier(2), {}

    def run(decision):
        service, _ = setup(repository(client))
        barrier.wait()
        try:
            outcomes[decision] = getattr(service, decision)(
                first.approval_id, APPROVER, profile=PROFILE, expected_version=1
            )
        except (ApprovalConflictError, ApprovalInvalidTransitionError) as error:
            outcomes[decision] = error

    threads = [Thread(target=run, args=(decision,)) for decision in ("approve", "reject")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    won = [out for out in outcomes.values() if isinstance(out, ApprovalRecord)]
    assert len(outcomes) == 2 and len(won) == 1
    reader = repository(client)
    assert reader.get(first.approval_id) == won[0]
    assert reader.history(first.approval_id) == (first, won[0])
    gate, _ = setup(repository(client))
    assert gate.approval_gate_satisfied(
        first.approval_id, git_request(), profile=PROFILE, initiative_revision=7
    ) is (won[0].status is ApprovalStatus.APPROVED)


def _existing_suite():
    """The approval service tests that build their repository through `setup()`, expanded
    over their own parameters. Those that need SQLite or subclass the in-memory class are
    specific to those adapters."""
    cases = []
    for name, function in sorted(vars(approval_suite).items()):
        if not name.startswith("test_") or "sqlite" in name or "failure" in name:
            continue
        marks = [m for m in getattr(function, "pytestmark", ()) if m.name == "parametrize"]
        if not marks:
            cases.append(pytest.param(function, {}, id=name))
            continue
        (mark,) = marks
        for index, value in enumerate(mark.args[1]):
            cases.append(pytest.param(function, {mark.args[0]: value}, id=f"{name}-{index}"))
    return cases


@pytest.mark.parametrize("function, arguments", _existing_suite())
def test_existing_approval_service_suite_passes_over_dynamodb(function, arguments, monkeypatch):
    built = []

    def durable():
        built.append(repository())
        return built[-1]

    monkeypatch.setattr(approval_suite, "InMemoryApprovalRepository", durable)
    function(**arguments)
    assert built and all(isinstance(repo, DynamoDbApprovalRepository) for repo in built)


def test_the_existing_suite_was_actually_collected():
    names = {case.values[0].__name__ for case in _existing_suite()}
    assert {
        "test_request_is_exact_idempotent_and_audited",
        "test_authorized_human_transition_preserves_history_and_audit",
        "test_version_conflict_and_exact_gate_binding",
        "test_records_are_immutable_and_queries_are_session_independent",
        "test_approval_gate_rechecks_revoked_base_permission",
    } <= names
    assert len(_existing_suite()) >= 12
