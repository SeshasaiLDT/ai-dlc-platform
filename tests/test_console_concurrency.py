"""AIDLC-82: competing administrative writes and their audit outcomes.

Interleavings are forced, not raced: a second administrator's whole request runs from inside a
dependency that the first request calls between its precondition check and its write. Everything
goes through the public service operations.
"""

import pytest
from support.console import ADMIN, ALPHA, PEER, ConsoleWorld

from ai_dlc.application.console.admin import (
    ActivateConfiguration,
    InitiativeRef,
    SetMembership,
)
from ai_dlc.application.console.errors import ConsoleError

ACTIVATED = "initiative.configuration_activated"
ACTIVATION_REQUESTED = "initiative.configuration_activation_requested"
ACTIVATION_FAILED = "initiative.configuration_activation_failed"
CHANGED = "initiative.membership_changed"
CHANGE_REQUESTED = "initiative.membership_change_requested"
CHANGE_FAILED = "initiative.membership_change_failed"


@pytest.fixture
def world():
    return ConsoleWorld()


def admin(world):
    return world.services.administration


def code(call, *args):
    with pytest.raises(ConsoleError) as caught:
        call(*args)
    return caught.value.code


def activation(world, *, approval: bool, expected_revision=1):
    document = world.initiatives.get(ALPHA).profile.model_dump(mode="json")
    document["policies"]["jira_write"] = {"enabled": True, "human_approval_required": approval}
    return ActivateConfiguration(
        initiative_id=ALPHA, profile=document, expected_revision=expected_revision
    )


def jira_needs_approval(world) -> bool:
    return world.initiatives.get(ALPHA).profile.policies.jira_write.human_approval_required


def events(world, target_type="initiative", target_id=ALPHA):
    page = world.audit_store.list_target(ALPHA, target_type, target_id, limit=100, cursor=None)
    return list(page.items)


def named(found, action):
    return [event for event in found if event.action == action]


def run_before(target, method, competitor):
    """Run ``competitor`` once, just before the next call of ``target.method``."""
    original = getattr(target, method)
    done = []

    def wrapper(*args, **kwargs):
        if not done:
            done.append(True)
            competitor()
        return original(*args, **kwargs)

    setattr(target, method, wrapper)
    return done


def fail_append(world, action):
    """The trail's store rejects events of one action."""
    original = world.audit_store.append

    def append(event):
        if event.action == action:
            raise RuntimeError("trail down")
        original(event)

    world.audit_store.append = append


# -- configuration ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dependency", "method"),
    [("_validation", "validate"), ("_audit", "record")],
    ids=["during-validation", "just-before-the-write"],
)
def test_a_competing_activation_after_the_revision_check_wins_and_is_not_overwritten(
    world, dependency, method
):
    stale = activation(world, approval=False)
    winner = activation(world, approval=True)
    ran = run_before(
        getattr(admin(world), dependency), method, lambda: admin(world).activate(winner, ADMIN)
    )
    assert code(admin(world).activate, stale, ADMIN) == "stale_revision"
    assert ran
    assert world.initiatives.get(ALPHA).current_revision == 2
    assert jira_needs_approval(world)  # the winning policy stays in force
    assert len(world.initiatives.list_revisions(ALPHA)) == 2

    found = events(world)
    (success,) = named(found, ACTIVATED)
    assert success.result == "success"
    assert success.details == {"from_revision": 1, "to_revision": 2}
    (failed,) = named(found, ACTIVATION_FAILED)
    assert (failed.result, failed.reason_code) == ("failure", "stale_revision")
    # The loser's events are its request and its failure: no success under its correlation ID.
    assert failed.correlation_id != success.correlation_id
    assert [e.result for e in named(found, ACTIVATION_REQUESTED)] == ["unknown", "unknown"]


def test_registry_updates_without_an_expected_revision_behave_as_before(world):
    profile = world.initiatives.get(ALPHA).profile
    assert world.initiatives.update(ALPHA, profile).current_revision == 2
    assert world.initiatives.update(ALPHA, profile).current_revision == 3


def test_a_failed_configuration_write_changes_nothing_and_claims_no_success(world):
    def broken(*args, **kwargs):
        raise RuntimeError("storage down")

    world.initiatives._repository.append_revision = broken  # noqa: SLF001
    request = activation(world, approval=True)
    assert code(admin(world).activate, request, ADMIN) == "configuration_storage_failed"
    assert world.initiatives.get(ALPHA).current_revision == 1
    found = events(world)
    assert not named(found, ACTIVATED)
    (failed,) = named(found, ACTIVATION_FAILED)
    assert (failed.result, failed.reason_code) == ("unknown", "configuration_storage_failed")


def test_an_audit_failure_after_the_commit_is_reported_without_inviting_a_retry(world):
    fail_append(world, ACTIVATED)
    request = activation(world, approval=True)
    view = admin(world).activate(request, ADMIN)
    assert (view.revision, view.audit_recorded) == (2, False)
    assert jira_needs_approval(world)
    found = events(world)
    assert not named(found, ACTIVATED)
    assert len(named(found, ACTIVATION_REQUESTED)) == 1  # the trace to reconcile
    assert world.audit.failures == 1
    # Repeating it anyway cannot apply it twice.
    assert code(admin(world).activate, request, ADMIN) == "stale_revision"
    assert world.initiatives.get(ALPHA).current_revision == 2


def test_a_registry_event_failure_after_the_commit_is_not_reported_as_a_failed_write(world):
    def broken(event):
        raise RuntimeError("sink down")

    world.initiatives._event_sink.publish = broken  # noqa: SLF001
    view = admin(world).activate(activation(world, approval=True), ADMIN)
    assert (view.revision, view.audit_recorded) == (2, False)
    assert len(named(events(world), ACTIVATED)) == 1


def test_a_recorded_activation_says_so(world):
    assert admin(world).activate(activation(world, approval=True), ADMIN).audit_recorded is True


# -- memberships ------------------------------------------------------------------------------


def member(world, principal_id):
    items = admin(world).members(InitiativeRef(initiative_id=ALPHA), ADMIN).items
    return next((m for m in items if m.principal_id == principal_id), None)


def change(principal_id, *roles, etag=None, enabled=True):
    return SetMembership(
        initiative_id=ALPHA,
        principal_id=principal_id,
        roles=roles,
        enabled=enabled,
        expected_etag=etag,
    )


def membership_events(world, principal_id):
    return events(world, "membership", principal_id)


def assert_one_winner(world, principal_id):
    found = membership_events(world, principal_id)
    (success,) = named(found, CHANGED)
    (failed,) = named(found, CHANGE_FAILED)
    assert success.result == "success"
    assert (failed.result, failed.reason_code) == ("failure", "stale_membership")
    assert failed.correlation_id != success.correlation_id
    return success


def test_only_one_of_two_competing_membership_updates_is_applied(world):
    etag = member(world, PEER.subject_id).etag
    winner = change(PEER.subject_id, "viewer", etag=etag)
    run_before(admin(world)._audit, "record", lambda: admin(world).set_member(winner, ADMIN))  # noqa: SLF001
    loser = change(PEER.subject_id, "developer", "reviewer", etag=etag)
    assert code(admin(world).set_member, loser, ADMIN) == "stale_membership"
    assert member(world, PEER.subject_id).roles == ("viewer",)
    assert assert_one_winner(world, PEER.subject_id).details["roles"] == ["viewer"]


def test_only_one_of_two_simultaneous_creations_is_applied(world):
    winner = change("new-user", "viewer")
    run_before(admin(world)._audit, "record", lambda: admin(world).set_member(winner, ADMIN))  # noqa: SLF001
    assert code(admin(world).set_member, change("new-user", "developer"), ADMIN) == (
        "stale_membership"
    )
    assert member(world, "new-user").roles == ("viewer",)
    assert_one_winner(world, "new-user")


def test_an_edit_read_before_a_disable_and_enable_round_trip_stays_stale(world):
    old = member(world, PEER.subject_id).etag
    off = admin(world).set_member(
        change(PEER.subject_id, "developer", etag=old, enabled=False), ADMIN
    )
    on = admin(world).set_member(change(PEER.subject_id, "developer", etag=off.etag), ADMIN)
    assert (on.roles, on.enabled) == (("developer",), True)  # same content as at the start
    assert len({old, off.etag, on.etag}) == 3
    stale = change(PEER.subject_id, "viewer", etag=old)
    assert code(admin(world).set_member, stale, ADMIN) == "stale_membership"
    assert member(world, PEER.subject_id).roles == ("developer",)
    assert len(named(membership_events(world, PEER.subject_id), CHANGED)) == 2


def test_an_edit_read_before_a_role_change_stays_stale(world):
    old = member(world, PEER.subject_id).etag
    reviewer = admin(world).set_member(change(PEER.subject_id, "reviewer", etag=old), ADMIN)
    admin(world).set_member(change(PEER.subject_id, "developer", etag=reviewer.etag), ADMIN)
    stale = change(PEER.subject_id, "developer", etag=old, enabled=False)
    assert code(admin(world).set_member, stale, ADMIN) == "stale_membership"
    assert member(world, PEER.subject_id).enabled


def test_an_unavailable_trail_stops_a_membership_change(world):
    etag = member(world, PEER.subject_id).etag
    fail_append(world, CHANGE_REQUESTED)
    request = change(PEER.subject_id, "viewer", etag=etag)
    assert code(admin(world).set_member, request, ADMIN) == "audit_unavailable"
    assert member(world, PEER.subject_id).roles == ("developer",)


def test_a_failed_membership_write_claims_no_success(world):
    etag = member(world, PEER.subject_id).etag

    def broken(*args, **kwargs):
        raise RuntimeError("storage down")

    world.memberships.put_membership = broken
    request = change(PEER.subject_id, "viewer", etag=etag)
    assert code(admin(world).set_member, request, ADMIN) == "membership_storage_failed"
    assert member(world, PEER.subject_id).roles == ("developer",)
    found = membership_events(world, PEER.subject_id)
    assert not named(found, CHANGED)
    assert [e.result for e in named(found, CHANGE_FAILED)] == ["unknown"]


def test_a_membership_audit_failure_after_the_commit_returns_the_new_version(world):
    etag = member(world, PEER.subject_id).etag
    fail_append(world, CHANGED)
    saved = admin(world).set_member(change(PEER.subject_id, "viewer", etag=etag), ADMIN)
    assert saved.audit_recorded is False and saved.etag != etag
    assert member(world, PEER.subject_id).roles == ("viewer",)
    assert not named(membership_events(world, PEER.subject_id), CHANGED)
    again = change(PEER.subject_id, "viewer", etag=etag)
    assert code(admin(world).set_member, again, ADMIN) == "stale_membership"
