"""AIDLC-77/78/81: caller access, initiative directory and tool-approval decisions."""

import asyncio

import pytest
from support.console import (
    ADMIN,
    ALPHA,
    BETA,
    BETA_ADMIN,
    OWNER,
    PEER,
    REVIEWER,
    STRANGER,
    VIEWER,
    ConsoleWorld,
)

from ai_dlc.adapters.orchestrator.operations import dispatch
from ai_dlc.application.console.access import AccessRequest, ListInitiatives
from ai_dlc.application.console.approvals import ApprovalRef, DecideApproval, ListApprovals
from ai_dlc.application.console.errors import ConsoleError
from ai_dlc.domain.identity import InitiativeMembership, Role


@pytest.fixture
def world():
    return ConsoleWorld()


def code(call, *args):
    with pytest.raises(ConsoleError) as caught:
        call(*args)
    return caught.value.code


# -- directory and access ---------------------------------------------------------------------


def test_the_directory_lists_only_the_initiatives_the_caller_belongs_to(world):
    access = world.services.access
    assert [i.initiative_id for i in access.list(ListInitiatives(), REVIEWER).items] == [
        ALPHA,
        BETA,
    ]
    assert [i.initiative_id for i in access.list(ListInitiatives(), OWNER).items] == [ALPHA]
    assert access.list(ListInitiatives(), STRANGER).items == ()


def test_a_disabled_membership_or_initiative_is_not_listed(world):
    world.memberships.put_membership(
        InitiativeMembership(PEER.subject_id, ALPHA, (Role.DEVELOPER,), False), expected_version=1
    )
    assert world.services.access.list(ListInitiatives(), PEER).items == ()
    world.initiatives.disable(BETA)
    assert [
        i.initiative_id for i in world.services.access.list(ListInitiatives(), REVIEWER).items
    ] == [ALPHA]


def test_access_reflects_current_roles_and_is_denied_outside_the_initiative(world):
    access = world.services.access
    admin = access.get(AccessRequest(initiative_id=ALPHA), ADMIN)
    assert admin.can_manage_configuration and admin.can_manage_memberships
    assert admin.can_decide_approvals
    owner = access.get(AccessRequest(initiative_id=ALPHA), OWNER)
    assert owner.can_create_workspace and not owner.can_manage_configuration
    assert not owner.can_decide_approvals
    viewer = access.get(AccessRequest(initiative_id=ALPHA), VIEWER)
    assert not viewer.can_create_workspace
    assert code(access.get, AccessRequest(initiative_id=BETA), OWNER) == "authorization_failed"
    # A role change is visible on the very next call; nothing is cached for the browser.
    world.memberships.put_membership(
        InitiativeMembership(OWNER.subject_id, ALPHA, (Role.VIEWER,)), expected_version=1
    )
    assert not access.get(AccessRequest(initiative_id=ALPHA), OWNER).can_create_workspace


# -- approvals --------------------------------------------------------------------------------


def test_listing_requires_the_approval_permission_and_the_initiative(world):
    world.request_approval()
    world.request_approval(requester=BETA_ADMIN, initiative=BETA, key="beta-1")
    review = world.services.approval_review
    assert code(review.list, ListApprovals(initiative_id=ALPHA), OWNER) == "authorization_failed"
    assert code(review.list, ListApprovals(initiative_id=ALPHA), STRANGER) == "authorization_failed"
    items = review.list(ListApprovals(initiative_id=ALPHA), REVIEWER).items
    assert len(items) == 1 and items[0].status == "pending" and items[0].can_decide
    assert items[0].operation == "push" and items[0].target["branch_name"] == "feature/x"
    assert "requires human approval" in items[0].reason
    # The reviewer is a viewer in beta: no approval permission there.
    assert code(review.list, ListApprovals(initiative_id=BETA), REVIEWER) == "authorization_failed"


def test_an_approval_from_another_initiative_is_not_found(world):
    beta = world.request_approval(requester=BETA_ADMIN, initiative=BETA, key="beta-1")
    review = world.services.approval_review
    ref = ApprovalRef(initiative_id=ALPHA, approval_id=beta.approval_id)
    assert code(review.get, ref, REVIEWER) == "approval_not_found"
    decide = DecideApproval(initiative_id=ALPHA, approval_id=beta.approval_id, expected_version=1)
    assert code(review.approve, decide, REVIEWER) == "approval_not_found"
    assert world.approval_store.get(beta.approval_id).status.value == "pending"


def test_approve_records_the_decision_and_its_audit_trail(world):
    pending = world.request_approval()
    review = world.services.approval_review
    decide = DecideApproval(
        initiative_id=ALPHA, approval_id=pending.approval_id, expected_version=1
    )
    view = review.approve(decide, REVIEWER)
    assert (view.status, view.decided_by, view.version) == ("approved", REVIEWER.subject_id, 2)
    assert ("approval.approved", REVIEWER.subject_id) in world.audit_actions(
        "approval", pending.approval_id, ALPHA
    )
    # Repeating the same decision by the same reviewer is idempotent.
    assert review.approve(decide, REVIEWER).status == "approved"


def test_reject_and_a_stale_or_conflicting_decision(world):
    pending = world.request_approval()
    review = world.services.approval_review
    stale = DecideApproval(initiative_id=ALPHA, approval_id=pending.approval_id, expected_version=5)
    assert code(review.reject, stale, REVIEWER) == "stale_approval"
    assert world.approval_store.get(pending.approval_id).status.value == "pending"
    fresh = DecideApproval(initiative_id=ALPHA, approval_id=pending.approval_id, expected_version=1)
    assert review.reject(fresh, REVIEWER).status == "rejected"
    # Once decided, the opposite decision (or another reviewer's) is a conflict, not an overwrite.
    assert code(review.approve, fresh, REVIEWER) == "approval_already_decided"
    assert code(review.approve, fresh, ADMIN) == "approval_already_decided"


def test_denied_roles_and_self_approval_cannot_decide(world):
    pending = world.request_approval(requester=ADMIN)
    review = world.services.approval_review
    decide = DecideApproval(
        initiative_id=ALPHA, approval_id=pending.approval_id, expected_version=1
    )
    for caller in (OWNER, PEER, VIEWER, STRANGER, BETA_ADMIN):
        assert code(review.approve, decide, caller) == "authorization_failed"
    # The requester holds the permission but may never decide their own request.
    assert code(review.approve, decide, ADMIN) == "authorization_failed"
    assert world.approval_store.get(pending.approval_id).status.value == "pending"
    assert world.audit_actions("approval", pending.approval_id, ALPHA) == [
        ("approval.pending", ADMIN.subject_id)
    ]


def test_the_decision_is_shown_against_the_linked_tasks_persisted_state(world):
    from ai_dlc.application.workspace.service import (
        CreateTask,
        CreateWorkspace,
        LinkApproval,
    )

    workspace = world.workspaces.create(
        CreateWorkspace(initiative_id=ALPHA, name="ws", visibility="private"), OWNER
    )
    task = world.workspaces.create_task(
        CreateTask(initiative_id=ALPHA, workspace_id=workspace.workspace_id, title="Ship it"), OWNER
    )
    pending = world.request_approval()
    world.workspaces.link_approval(
        LinkApproval(
            initiative_id=ALPHA,
            workspace_id=workspace.workspace_id,
            task_id=task.task_id,
            approval_id=pending.approval_id,
        ),
        OWNER,
    )
    review = world.services.approval_review
    view = review.get(ApprovalRef(initiative_id=ALPHA, approval_id=pending.approval_id), REVIEWER)
    assert view.task.title == "Ship it" and view.task.state == "waiting"
    assert "Neither starts the task" in view.effect
    decided = review.approve(
        DecideApproval(initiative_id=ALPHA, approval_id=pending.approval_id, expected_version=1),
        REVIEWER,
    )
    assert decided.status == "approved" and decided.task.state == "waiting"
    assert "currently waiting" in decided.effect
    # The requester can read their own approval; another member cannot.
    ref = ApprovalRef(initiative_id=ALPHA, approval_id=pending.approval_id)
    assert review.get(ref, OWNER).can_decide is False
    assert code(review.get, ref, PEER) == "approval_not_found"


def test_the_http_dispatch_maps_console_errors_to_statuses(world):
    class Deps:
        access = world.services.access
        approval_review = world.services.approval_review

    pending = world.request_approval()

    def call(operation, request, principal):
        return asyncio.run(dispatch(Deps, {"operation": operation, "request": request}, principal))

    status, body = call("initiative.list", {}, OWNER)
    assert status == 200 and body["items"][0]["initiative_id"] == ALPHA
    assert call("access.get", {"initiative_id": BETA}, OWNER) == (
        403,
        {"error": "authorization_failed"},
    )
    decide = {"initiative_id": ALPHA, "approval_id": pending.approval_id, "expected_version": 9}
    assert call("approval.approve", decide, REVIEWER) == (409, {"error": "stale_approval"})
    assert call("approval.approve", {**decide, "extra": 1}, REVIEWER) == (
        400,
        {"error": "invalid_request"},
    )
    assert call("approval.get", {"initiative_id": ALPHA, "approval_id": "nope"}, REVIEWER) == (
        404,
        {"error": "approval_not_found"},
    )
