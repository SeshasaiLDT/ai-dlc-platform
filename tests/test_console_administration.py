"""AIDLC-82: initiative configuration (validate, activate, history) and memberships."""

import pytest
from support.console import (
    ADMIN,
    ALPHA,
    BETA,
    BETA_ADMIN,
    OWNER,
    PEER,
    REVIEWER,
    ROOT,
    STRANGER,
    VIEWER,
    ConsoleWorld,
)

from ai_dlc.application.console.access import AccessRequest
from ai_dlc.application.console.admin import (
    ActivateConfiguration,
    InitiativeRef,
    OnboardInitiative,
    ProfileChange,
    SetMembership,
)
from ai_dlc.application.console.errors import ConsoleError
from ai_dlc.application.initiatives.errors import InitiativeNotFoundError
from ai_dlc.domain.identity import Principal


@pytest.fixture
def world():
    return ConsoleWorld()


def code(call, *args):
    with pytest.raises(ConsoleError) as caught:
        call(*args)
    return caught.value.code


def edited(world, initiative=ALPHA, **policy):
    document = world.initiatives.get(initiative).profile.model_dump(mode="json")
    document["policies"]["jira_write"] = {"enabled": True, **policy}
    return document


def ref(initiative=ALPHA):
    return InitiativeRef(initiative_id=initiative)


# -- configuration ----------------------------------------------------------------------------


def test_only_policy_managers_can_read_validate_or_activate(world):
    admin = world.services.administration
    document = edited(world, human_approval_required=True)
    activate = ActivateConfiguration(initiative_id=ALPHA, profile=document, expected_revision=1)
    for caller in (OWNER, PEER, VIEWER, REVIEWER, STRANGER, BETA_ADMIN):
        assert code(admin.get, ref(), caller) == "authorization_failed"
        assert code(
            admin.validate, ProfileChange(initiative_id=ALPHA, profile=document), caller
        ) == ("authorization_failed")
        assert code(admin.activate, activate, caller) == "authorization_failed"
    assert world.initiatives.get(ALPHA).current_revision == 1  # nothing changed


def test_members_get_logical_choices_but_not_the_configuration(world):
    options = world.services.administration.options(ref(), OWNER)
    assert options.repositories[0].id == "repo-one" and options.name
    assert code(world.services.administration.options, ref(BETA), OWNER) == "authorization_failed"


def test_validation_reports_schema_and_readiness_findings_without_changing_anything(world):
    admin = world.services.administration
    good = admin.validate(ProfileChange(initiative_id=ALPHA, profile=edited(world)), ADMIN)
    assert good.valid and good.current_revision == 1
    bad = edited(world)
    bad["policies"]["servicenow_write"] = {"enabled": True, "human_approval_required": False}
    result = admin.validate(ProfileChange(initiative_id=ALPHA, profile=bad), ADMIN)
    assert not result.valid
    assert any(f.code == "write_policy_requires_integration" for f in result.findings)
    broken = edited(world)
    del broken["teams"]
    schema = admin.validate(ProfileChange(initiative_id=ALPHA, profile=broken), ADMIN)
    assert not schema.valid and schema.findings[0].validator == "schema"
    assert "travel" not in schema.model_dump_json()  # field paths only, never submitted values
    assert world.initiatives.get(ALPHA).current_revision == 1


def test_activation_revalidates_checks_the_revision_and_records_history_and_audit(world):
    admin = world.services.administration
    invalid = edited(world)
    invalid["policies"]["servicenow_write"] = {"enabled": True, "human_approval_required": False}
    assert (
        code(
            admin.activate,
            ActivateConfiguration(initiative_id=ALPHA, profile=invalid, expected_revision=1),
            ADMIN,
        )
        == "validation_failed"
    )
    stale = ActivateConfiguration(initiative_id=ALPHA, profile=edited(world), expected_revision=7)
    assert code(admin.activate, stale, ADMIN) == "stale_revision"
    fresh = ActivateConfiguration(
        initiative_id=ALPHA,
        profile=edited(world, human_approval_required=True),
        expected_revision=1,
    )
    view = admin.activate(fresh, ADMIN)
    assert view.revision == 2
    assert view.profile["policies"]["jira_write"]["human_approval_required"] is True
    # Replaying the same request is now stale: a second administrator cannot overwrite blindly.
    assert code(admin.activate, fresh, ADMIN) == "stale_revision"
    history = admin.revisions(ref(), ADMIN)
    assert history.current_revision == 2
    assert [(r.revision, r.reason) for r in history.items] == [(2, "updated"), (1, "created")]
    actions = world.audit_actions("initiative", ALPHA, ALPHA)
    assert ("initiative.configuration_activated", ADMIN.subject_id) in actions
    # The change applies to enforcement immediately.
    assert (
        world.services.access.get(AccessRequest(initiative_id=ALPHA), OWNER).initiative_revision
        == 2
    )


def test_configuration_of_one_initiative_cannot_be_changed_through_another(world):
    admin = world.services.administration
    document = edited(world, BETA)
    wrong = ActivateConfiguration(initiative_id=ALPHA, profile=document, expected_revision=1)
    assert code(admin.activate, wrong, ADMIN) == "validation_failed"
    cross = ActivateConfiguration(initiative_id=BETA, profile=document, expected_revision=1)
    assert code(admin.activate, cross, ADMIN) == "authorization_failed"
    assert world.initiatives.get(BETA).current_revision == 1


def test_an_unavailable_audit_trail_stops_the_change(world):
    class Down:
        def event(self, **fields):
            return fields

        def record(self, event):
            from ai_dlc.application.audit.trail import AuditError

            raise AuditError("audit_unavailable")

    world.services.administration._audit = Down()  # noqa: SLF001
    change = ActivateConfiguration(
        initiative_id=ALPHA,
        profile=edited(world, human_approval_required=True),
        expected_revision=1,
    )
    assert code(world.services.administration.activate, change, ADMIN) == "audit_unavailable"
    assert world.initiatives.get(ALPHA).current_revision == 1


# -- memberships ------------------------------------------------------------------------------


def test_only_membership_managers_can_list_or_change_members(world):
    admin = world.services.administration
    change = SetMembership(initiative_id=ALPHA, principal_id="new-user", roles=("developer",))
    for caller in (OWNER, VIEWER, REVIEWER, STRANGER, BETA_ADMIN):
        assert code(admin.members, ref(), caller) == "authorization_failed"
        assert code(admin.set_member, change, caller) == "authorization_failed"
    assert world.memberships.find_membership("new-user", ALPHA) is None


def test_membership_changes_are_versioned_audited_and_bounded(world):
    admin = world.services.administration
    created = admin.set_member(
        SetMembership(initiative_id=ALPHA, principal_id="new-user", roles=("developer",)), ADMIN
    )
    assert created.roles == ("developer",)
    listed = {m.principal_id: m for m in admin.members(ref(), ADMIN).items}
    assert "new-user" in listed
    # A concurrent change since the administrator looked is a conflict.
    lost = SetMembership(
        initiative_id=ALPHA, principal_id="new-user", roles=("viewer",), expected_etag="old"
    )
    assert code(admin.set_member, lost, ADMIN) == "stale_membership"
    again = SetMembership(
        initiative_id=ALPHA, principal_id="new-user", roles=("viewer",), expected_etag=created.etag
    )
    assert admin.set_member(again, ADMIN).roles == ("viewer",)
    assert (
        code(
            admin.set_member,
            SetMembership(initiative_id=ALPHA, principal_id="x", roles=("platform_admin",)),
            ADMIN,
        )
        == "invalid_role"
    )
    assert (
        code(
            admin.set_member,
            SetMembership(initiative_id=ALPHA, principal_id="x", roles=("nope",)),
            ADMIN,
        )
        == "invalid_role"
    )
    own = SetMembership(
        initiative_id=ALPHA, principal_id=ADMIN.subject_id, roles=("viewer",), expected_etag="x"
    )
    assert code(admin.set_member, own, ADMIN) == "cannot_modify_self"
    actions = world.audit_actions("membership", "new-user", ALPHA)
    assert actions.count(("initiative.membership_changed", ADMIN.subject_id)) == 2


def test_revoking_access_takes_effect_on_the_next_request(world):
    admin = world.services.administration
    current = world.memberships.find_membership(PEER.subject_id, ALPHA)
    from ai_dlc.application.console.admin import etag_of

    admin.set_member(
        SetMembership(
            initiative_id=ALPHA,
            principal_id=PEER.subject_id,
            roles=("developer",),
            enabled=False,
            expected_etag=etag_of(current),
        ),
        ADMIN,
    )
    assert code(world.services.access.get, AccessRequest(initiative_id=ALPHA), PEER) == (
        "authorization_failed"
    )


# -- onboarding ----------------------------------------------------------------------------


def gamma(world, **changes):
    document = world.initiatives.get(ALPHA).profile.model_dump(mode="json")
    document["initiative"] = {**document["initiative"], "id": "gamma", "name": "Gamma"}
    return OnboardInitiative(
        **{
            "initiative_id": "gamma",
            "profile": document,
            "administrator_id": "gamma-admin",
            **changes,
        }
    )


def test_a_platform_administrator_onboards_an_initiative_and_its_first_administrator(world):
    admin = world.services.administration
    preview = admin.onboard(gamma(world, dry_run=True), ROOT)
    assert (preview.valid, preview.created) == (True, False)
    with pytest.raises(InitiativeNotFoundError):
        world.initiatives.get("gamma")

    result = admin.onboard(gamma(world), ROOT)
    assert (result.created, result.revision, result.audit_recorded) == (True, 1, True)
    newcomer = Principal("gamma-admin", "test")
    # The named administrator, and nobody else, now runs the initiative.
    assert admin.get(InitiativeRef(initiative_id="gamma"), newcomer).revision == 1
    assert code(admin.get, InitiativeRef(initiative_id="gamma"), ADMIN) == "authorization_failed"
    assert code(admin.get, InitiativeRef(initiative_id="gamma"), ROOT) == "authorization_failed"
    assert {a for a, _ in world.audit_actions("initiative", "gamma", None)} == {
        "initiative.onboarding_requested",
        "initiative.onboarded",
    }
    assert code(admin.onboard, gamma(world, administrator_id="someone-else"), ROOT) == (
        "initiative_exists"
    )


def test_onboarding_is_refused_to_everyone_else_and_never_replaces_an_initiative(world):
    admin = world.services.administration
    assert code(admin.onboard, gamma(world), ADMIN) == "authorization_failed"
    assert code(admin.onboard, gamma(world), OWNER) == "authorization_failed"
    existing = world.initiatives.get(ALPHA).profile.model_dump(mode="json")
    assert (
        code(
            admin.onboard,
            OnboardInitiative(initiative_id=ALPHA, profile=existing, administrator_id="mallory"),
            ROOT,
        )
        == "initiative_exists"
    )
    invalid = gamma(world)
    broken = admin.onboard(
        invalid.model_copy(update={"profile": {**invalid.profile, "initiative": {"id": "gamma"}}}),
        ROOT,
    )
    assert (broken.valid, broken.created) == (False, False)
    assert broken.findings and broken.findings[0].code == "invalid_profile"
    assert world.audit_actions("initiative", "gamma", None) == []


def test_repeating_a_completed_onboarding_succeeds_without_writing_anything(world):
    admin = world.services.administration
    assert admin.onboard(gamma(world), ROOT).created is True
    before = world.audit_actions("initiative", "gamma", None)
    again = admin.onboard(gamma(world), ROOT)
    assert (again.created, again.revision, again.administrator_id) == (True, 1, "gamma-admin")
    assert world.audit_actions("initiative", "gamma", None) == before
    # Anything different is not a repeat: it is refused and nothing changes.
    assert code(admin.onboard, gamma(world, administrator_id="mallory"), ROOT) == (
        "initiative_exists"
    )
    assert world.memberships.find_membership("mallory", "gamma") is None


@pytest.mark.parametrize("durable", [False, True])
def test_platform_administrator_can_list_edit_and_delete_without_membership(durable):
    from ai_dlc.application.console.access import ListInitiatives
    from ai_dlc.application.console.admin import DeleteInitiative

    world = ConsoleWorld(durable_configuration=durable)
    admin = world.services.administration
    assert {item.initiative_id for item in admin.platform_list(ListInitiatives(), ROOT).items} == {
        ALPHA,
        BETA,
    }
    assert code(admin.get, ref(), ROOT) == "authorization_failed"
    document = admin.platform_get(ref(), ROOT).profile
    document["initiative"]["name"] = "Renamed initiative"
    change = ActivateConfiguration(initiative_id=ALPHA, profile=document, expected_revision=1)
    assert admin.platform_validate(change, ROOT).valid
    updated = admin.platform_activate(change, ROOT)
    assert (updated.revision, updated.profile["initiative"]["name"]) == (2, "Renamed initiative")
    delete = DeleteInitiative(initiative_id=ALPHA, expected_revision=2, confirmation=ALPHA)
    assert (
        code(admin.platform_delete, delete.model_copy(update={"expected_revision": 1}), ROOT)
        == "stale_revision"
    )
    assert (
        code(admin.platform_delete, delete.model_copy(update={"confirmation": BETA}), ROOT)
        == "invalid_confirmation"
    )
    deleted = admin.platform_delete(delete, ROOT)
    assert deleted.status == "disabled" and deleted.audit_recorded is True
    assert admin.platform_delete(delete, ROOT).status == "disabled"
    assert code(admin.platform_activate, change, ROOT) == "initiative_disabled"
    assert (
        code(world.services.access.get, AccessRequest(initiative_id=ALPHA), OWNER)
        == "authorization_failed"
    )
    assert ALPHA not in {
        item.initiative_id for item in world.services.access.list(ListInitiatives(), OWNER).items
    }
    assert world.initiatives.get_revision(ALPHA, 1).revision == 1
    assert world.initiatives.get_revision(ALPHA, 2).revision == 2
    assert {a for a, _ in world.audit_actions("initiative", ALPHA, None)} == {
        "initiative.configuration_activation_requested",
        "initiative.configuration_activated",
        "initiative.deletion_requested",
        "initiative.deleted",
    }


def test_platform_lifecycle_rejects_initiative_only_admins_and_reuses_no_deleted_id(world):
    from ai_dlc.application.console.access import ListInitiatives
    from ai_dlc.application.console.admin import DeleteInitiative

    admin = world.services.administration
    assert code(admin.platform_list, ListInitiatives(), ADMIN) == "authorization_failed"
    assert code(admin.platform_get, ref(), ADMIN) == "authorization_failed"
    change = ActivateConfiguration(initiative_id=ALPHA, profile=edited(world), expected_revision=1)
    assert code(admin.platform_validate, change, ADMIN) == "authorization_failed"
    assert code(admin.platform_activate, change, ADMIN) == "authorization_failed"
    assert (
        code(
            admin.platform_delete,
            DeleteInitiative(initiative_id=ALPHA, expected_revision=1, confirmation=ALPHA),
            ADMIN,
        )
        == "authorization_failed"
    )
    assert admin.onboard(gamma(world), ROOT).created
    admin.platform_delete(
        DeleteInitiative(initiative_id="gamma", expected_revision=1, confirmation="gamma"), ROOT
    )
    assert code(admin.onboard, gamma(world), ROOT) == "initiative_exists"
