"""Durable configuration registries on the operational table: initiatives, memberships,
platform administrators and model deployments, against the in-process DynamoDB double."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import support.console as console_support
from support.operational import TABLE, TickingClock
from test_gateway import A, B
from test_model_registry import ADMIN, NOW, USER, spec

from ai_dlc.adapters.authorization import (
    DynamoDbMembershipRepository,
    DynamoDbPlatformAdminRepository,
    InMemoryAuthorizationAuditSink,
    InMemoryMembershipRepository,
)
from ai_dlc.adapters.dynamodb import keys
from ai_dlc.adapters.dynamodb.local import LocalDynamoDbClient
from ai_dlc.adapters.dynamodb.schema import MAX_ITEM_BYTES, table_definition
from ai_dlc.adapters.dynamodb.table import StoreUnavailable
from ai_dlc.adapters.initiatives import (
    DynamoDbInitiativeRepository,
    InitiativeDocumentTooLargeError,
    InMemoryRegistryEventSink,
)
from ai_dlc.adapters.model_registry import DynamoDbModelRegistryRepository
from ai_dlc.application.authorization import (
    AuthorizationDeniedError,
    AuthorizationService,
    RoleGrant,
    RolePolicy,
)
from ai_dlc.application.authorization.decisions import PlatformAuthorizationRequest
from ai_dlc.application.authorization.ports import (
    MembershipVersionConflictError,
    VersionedMembership,
)
from ai_dlc.application.console.admin import SetMembership
from ai_dlc.application.console.errors import ConsoleError
from ai_dlc.application.initiatives import InitiativeRegistry
from ai_dlc.application.initiatives.errors import (
    InitiativeAlreadyExistsError,
    InitiativeNotFoundError,
    InitiativeRevisionConflictError,
)
from ai_dlc.application.initiatives.models import (
    ConfigurationRevision,
    ConfigurationRevisionReason,
    InitiativeStatus,
    RegisteredInitiative,
)
from ai_dlc.application.model_registry import (
    DeploymentExistsError,
    DeploymentNotFoundError,
    ModelRegistryAdmin,
    ModelRegistryAuditError,
    ModelRegistryReader,
    PricingMetadata,
    RegistryOperation,
    RevisionConflictError,
)
from ai_dlc.application.model_registry.models import ModelRegistryAuditEvent, RegisteredModel
from ai_dlc.domain.identity import (
    AdminPermission,
    InitiativeMembership,
    MembershipDisabledError,
    MembershipNotFoundError,
    Role,
)
from ai_dlc.domain.initiative import InitiativeProfile, load_initiative_profile

ROOT = Path(__file__).resolve().parents[1]
ATLAS = load_initiative_profile(ROOT / "configs/initiatives/samples/atlas-travel.yaml")
ALPHA, BETA = A.initiative.id, B.initiative.id


@pytest.fixture
def client():
    return LocalDynamoDbClient(table_definition(TABLE))


def stored(client) -> dict:
    return {key: dict(item) for key, item in client._tables[TABLE]["items"].items()}


def renamed(profile: InitiativeProfile, name: str) -> InitiativeProfile:
    document = profile.model_dump(mode="json")
    document["initiative"]["name"] = name
    return InitiativeProfile.model_validate(document)


def registration(profile, at=NOW):
    registered = RegisteredInitiative(profile, InitiativeStatus.ACTIVE, at, at)
    first = ConfigurationRevision(
        profile.initiative.id, 1, profile, at, ConfigurationRevisionReason.CREATED
    )
    return registered, first


def next_revision(current, profile, at, reason=ConfigurationRevisionReason.UPDATED, source=None):
    number = current.current_revision + 1
    revision = ConfigurationRevision(current.id, number, profile, at, reason, source)
    return replace(current, profile=profile, current_revision=number, updated_at=at), revision


# -- initiatives ------------------------------------------------------------------------------


def test_initiative_and_revisions_round_trip_and_are_visible_to_another_runtime(client):
    first_runtime = DynamoDbInitiativeRepository(client, TABLE)
    second_runtime = DynamoDbInitiativeRepository(client, TABLE)
    for profile in (ATLAS, A, B):
        first_runtime.insert_with_revision(*registration(profile))
    registered, first = registration(ATLAS)
    assert second_runtime.find_by_id(ATLAS.initiative.id) == registered
    assert second_runtime.find_revision(ATLAS.initiative.id, 1) == first
    assert second_runtime.list_revisions(ATLAS.initiative.id) == (first,)
    assert [item.id for item in second_runtime.list_all()] == sorted(
        p.initiative.id for p in (ATLAS, A, B)
    )
    assert set(second_runtime.list_all()) == {registration(p)[0] for p in (ATLAS, A, B)}

    later = NOW + timedelta(minutes=5, microseconds=7)
    updated, second = next_revision(registered, renamed(ATLAS, "Atlas renamed"), later)
    second_runtime.append_revision(updated, second, expected_current=registered)
    assert first_runtime.find_by_id(ATLAS.initiative.id) == updated
    assert first_runtime.list_revisions(ATLAS.initiative.id) == (first, second)
    # History is immutable: the first snapshot still holds the original profile.
    assert first_runtime.find_revision(ATLAS.initiative.id, 1).profile == ATLAS


def test_unknown_initiatives_and_revisions_are_absent_not_errors(client):
    repository = DynamoDbInitiativeRepository(client, TABLE)
    repository.insert_with_revision(*registration(A))
    assert repository.list_all() == (registration(A)[0],)
    for missing in ("nope", "bad#id", ""):
        assert repository.find_by_id(missing) is None
        assert repository.find_revision(missing, 1) is None
        with pytest.raises(InitiativeNotFoundError):
            repository.list_revisions(missing)
    for number in (0, 2, -1, True, "1"):
        assert repository.find_revision(ALPHA, number) is None
    with pytest.raises(InitiativeNotFoundError):
        repository.replace(registration(B)[0])
    registered, _ = registration(B)
    with pytest.raises(InitiativeNotFoundError):
        repository.append_revision(*next_revision(registered, B, NOW), expected_current=registered)


def test_registering_an_existing_initiative_conflicts_and_changes_nothing(client):
    repository = DynamoDbInitiativeRepository(client, TABLE)
    repository.insert_with_revision(*registration(A))
    before = stored(client)
    with pytest.raises(InitiativeAlreadyExistsError):
        DynamoDbInitiativeRepository(client, TABLE).insert_with_revision(
            *registration(renamed(A, "Usurper"), NOW + timedelta(seconds=1))
        )
    with pytest.raises(InitiativeAlreadyExistsError):
        repository.insert(registration(A)[0])
    assert stored(client) == before
    # An inconsistent first revision is refused before anything is written.
    registered, first = registration(B)
    with pytest.raises(InitiativeRevisionConflictError):
        repository.insert_with_revision(registered, replace(first, profile=renamed(B, "Other")))
    assert stored(client) == before


def test_stale_append_conflicts_and_leaves_record_and_history_unchanged(client):
    repository = DynamoDbInitiativeRepository(client, TABLE)
    registered, _ = registration(A)
    repository.insert_with_revision(*registration(A))
    updated, second = next_revision(registered, renamed(A, "Second"), NOW + timedelta(seconds=1))
    repository.append_revision(updated, second, expected_current=registered)
    before = stored(client)
    stale = next_revision(registered, renamed(A, "Stale"), NOW + timedelta(seconds=2))
    with pytest.raises(InitiativeRevisionConflictError):
        repository.append_revision(*stale, expected_current=registered)
    # Skipping a revision number or lying about the observed state is refused too.
    skipped, _ = next_revision(updated, renamed(A, "Third"), NOW + timedelta(seconds=3))
    with pytest.raises(InitiativeRevisionConflictError):
        repository.append_revision(
            replace(skipped, current_revision=4),
            ConfigurationRevision(
                ALPHA,
                4,
                skipped.profile,
                skipped.updated_at,
                ConfigurationRevisionReason.UPDATED,
            ),
            expected_current=updated,
        )
    assert stored(client) == before
    assert repository.find_by_id(ALPHA) == updated


def test_concurrent_initiative_writers_exactly_one_wins(client):
    """Both runtimes read the same current record; the conditional transaction picks one."""
    one, two = (DynamoDbInitiativeRepository(client, TABLE) for _ in range(2))
    registered, _ = registration(A)
    one.insert_with_revision(*registration(A))
    attempts = [
        (repository, next_revision(registered, renamed(A, name), NOW + timedelta(seconds=1)))
        for repository, name in ((one, "From one"), (two, "From two"))
    ]
    # Interleave: each writer has already read the record when the other commits.
    reads = [repository._require(ALPHA) for repository, _ in attempts]
    assert reads[0] == reads[1]
    original = DynamoDbInitiativeRepository._require
    outcomes = []
    for (repository, (updated, revision)), read in zip(attempts, reads, strict=True):
        repository._require = lambda _id, read=read: read
        try:
            repository.append_revision(updated, revision, expected_current=registered)
            outcomes.append(updated)
        except InitiativeRevisionConflictError:
            outcomes.append(None)
        finally:
            del repository._require
    assert DynamoDbInitiativeRepository._require is original
    assert [outcome is not None for outcome in outcomes] == [True, False]
    assert two.find_by_id(ALPHA) == outcomes[0]
    assert [r.profile.initiative.name for r in two.list_revisions(ALPHA)] == [
        A.initiative.name,
        "From one",
    ]

    # The same holds for two registrations of one new ID.
    one.insert_with_revision(*registration(B))
    with pytest.raises(InitiativeAlreadyExistsError):
        two.insert_with_revision(*registration(B, NOW + timedelta(seconds=9)))
    assert one.find_by_id(BETA) == registration(B)[0]


def test_lifecycle_replace_is_conditional_and_never_changes_the_profile(client):
    repository = DynamoDbInitiativeRepository(client, TABLE)
    registered, first = registration(A)
    repository.insert_with_revision(registered, first)
    disabled = replace(
        registered, status=InitiativeStatus.DISABLED, updated_at=NOW + timedelta(seconds=1)
    )
    repository.replace_if_current(disabled, expected_current=registered)
    assert repository.find_by_id(ALPHA) == disabled
    with pytest.raises(InitiativeRevisionConflictError):
        repository.replace_if_current(registered, expected_current=registered)
    with pytest.raises(InitiativeRevisionConflictError):
        repository.replace(replace(disabled, profile=renamed(A, "Smuggled")))
    with pytest.raises(InitiativeRevisionConflictError):
        repository.replace(replace(disabled, current_revision=2))
    repository.replace(registered)
    assert repository.find_by_id(ALPHA) == registered
    assert repository.list_revisions(ALPHA) == (first,)
    # A write that loses the version race after reading is a conflict, not an overwrite.
    read = repository._require(ALPHA)
    repository.replace(disabled)
    repository._require = lambda _id: read
    with pytest.raises(InitiativeRevisionConflictError):
        repository.replace_if_current(
            replace(registered, updated_at=NOW + timedelta(seconds=5)), expected_current=registered
        )
    del repository._require
    assert repository.find_by_id(ALPHA) == disabled


def test_initiative_registry_service_runs_unchanged_on_the_durable_repository(client):
    clock = TickingClock()
    registry = InitiativeRegistry(
        DynamoDbInitiativeRepository(client, TABLE), InMemoryRegistryEventSink(), clock=clock
    )
    other_runtime = InitiativeRegistry(
        DynamoDbInitiativeRepository(client, TABLE), InMemoryRegistryEventSink(), clock=clock
    )
    for profile in (B, A):
        registry.create(profile)
    with pytest.raises(InitiativeAlreadyExistsError):
        other_runtime.create(A)
    assert [item.id for item in other_runtime.list()] == [ALPHA, BETA]

    second = renamed(A, "Second name")
    updated = other_runtime.update(ALPHA, second, expected_revision=1)
    assert updated.current_revision == 2 and registry.get(ALPHA) == updated
    with pytest.raises(InitiativeRevisionConflictError):
        registry.update(ALPHA, renamed(A, "Lost edit"), expected_revision=1)
    rolled_back = registry.rollback(ALPHA, 1)
    assert rolled_back.profile == A and rolled_back.current_revision == 3
    revisions = other_runtime.list_revisions(ALPHA)
    assert [(r.revision, r.reason.value, r.source_revision) for r in revisions] == [
        (1, "created", None),
        (2, "updated", None),
        (3, "rollback", 1),
    ]
    assert other_runtime.get_revision(ALPHA, 2).profile == second
    assert registry.disable(ALPHA).status is InitiativeStatus.DISABLED
    assert [i.id for i in other_runtime.list(status=InitiativeStatus.ACTIVE)] == [BETA]
    assert other_runtime.get(BETA).current_revision == 1


def test_rollback_revision_must_copy_an_existing_snapshot(client):
    repository = DynamoDbInitiativeRepository(client, TABLE)
    registered, _ = registration(A)
    repository.insert_with_revision(*registration(A))
    forged = renamed(A, "Never stored")
    with pytest.raises(InitiativeRevisionConflictError):
        repository.append_revision(
            *next_revision(registered, forged, NOW, ConfigurationRevisionReason.ROLLBACK, 1),
            expected_current=registered,
        )
    assert repository.list_revisions(ALPHA) == (registration(A)[1],)


def test_oversized_profile_fails_cleanly_and_writes_nothing(client):
    repository = DynamoDbInitiativeRepository(client, TABLE)
    document = A.model_dump(mode="json")
    template = document["integrations"]["git"]["repositories"][0]
    document["integrations"]["git"]["repositories"] = [
        template | {"id": f"repo-{index}", "name": f"repository-{index}"}
        for index in range(MAX_ITEM_BYTES // 100)
    ]
    try:
        huge = InitiativeProfile.model_validate(document)
    except ValueError:
        pytest.skip("the profile schema itself bounds this document below the item limit")
    with pytest.raises(InitiativeDocumentTooLargeError) as raised:
        repository.insert_with_revision(*registration(huge))
    assert "too large" in str(raised.value) and "Validation" not in str(raised.value)
    assert stored(client) == {}
    assert not any(operation == "transact_write_items" for operation, _ in client.calls)

    # The same guard protects an update of an initiative that already exists.
    registered, _ = registration(A)
    repository.insert_with_revision(*registration(A))
    before = stored(client)
    with pytest.raises(InitiativeDocumentTooLargeError):
        repository.append_revision(
            *next_revision(registered, huge, NOW + timedelta(seconds=1)),
            expected_current=registered,
        )
    assert stored(client) == before


def test_initiative_storage_failures_and_damaged_documents_never_leak_or_guess(client):
    repository = DynamoDbInitiativeRepository(client, TABLE)
    repository.insert_with_revision(*registration(A))
    before = stored(client)
    for operation, call in (
        ("get_item", lambda: repository.find_by_id(ALPHA)),
        ("query", repository.list_all),
        ("transact_write_items", lambda: repository.insert_with_revision(*registration(B))),
    ):
        client.fail(operation)
        with pytest.raises(StoreUnavailable) as raised:
            call()
        assert str(raised.value) == "" and raised.value.__cause__ is None
    assert stored(client) == before

    item = client._tables[TABLE]["items"][(keys.initiative_config_pk(ALPHA), keys.META)]
    item["doc"] = {"S": item["doc"]["S"].replace('"status":"active"', '"status":"paused"')}
    with pytest.raises(StoreUnavailable):
        repository.find_by_id(ALPHA)
    item["doc"] = {"S": before[(keys.initiative_config_pk(ALPHA), keys.META)]["doc"]["S"][:-1]}
    with pytest.raises(StoreUnavailable):
        repository.list_all()


# -- memberships ------------------------------------------------------------------------------


def assert_views_agree(repository, principals, initiatives):
    """The by-principal and by-initiative views hold the same memberships."""
    by_initiative = {
        entry.membership for initiative in initiatives
        for entry in repository.list_initiative_memberships(initiative)
    }  # fmt: skip
    by_principal = {
        membership for principal in principals
        for membership in repository.list_memberships(principal)
    }  # fmt: skip
    assert by_initiative == by_principal
    for membership in by_initiative:
        found = repository.find_membership(membership.principal_id, membership.initiative_id)
        assert found.membership == membership
    return by_initiative


def test_memberships_round_trip_and_both_listings_agree_after_every_change(client):
    repository = DynamoDbMembershipRepository(client, TABLE)
    other_runtime = DynamoDbMembershipRepository(client, TABLE)
    people = ("user-1", "ops#lead@example.com", "a%b")
    expected = set()
    changes = [
        (InitiativeMembership("user-1", ALPHA, (Role.DEVELOPER, Role.REVIEWER)), None),
        (InitiativeMembership("user-1", BETA, (Role.VIEWER,)), None),
        (InitiativeMembership("ops#lead@example.com", ALPHA, (Role.INITIATIVE_ADMIN,)), None),
        (InitiativeMembership("a%b", ALPHA, ()), None),
        (InitiativeMembership("user-1", ALPHA, (Role.VIEWER,)), 1),
        (InitiativeMembership("user-1", ALPHA, (Role.VIEWER,), enabled=False), 2),
        (InitiativeMembership("ops#lead@example.com", ALPHA, (Role.DEVELOPER,)), 1),
    ]
    for membership, expected_version in changes:
        saved = repository.put_membership(membership, expected_version=expected_version)
        assert saved == VersionedMembership(membership, (expected_version or 0) + 1)
        expected = {
            m for m in expected
            if (m.principal_id, m.initiative_id)
            != (membership.principal_id, membership.initiative_id)
        } | {membership}  # fmt: skip
        assert assert_views_agree(other_runtime, people, (ALPHA, BETA)) == expected

    assert other_runtime.list_memberships("user-1") == (
        InitiativeMembership("user-1", ALPHA, (Role.VIEWER,), enabled=False),
        InitiativeMembership("user-1", BETA, (Role.VIEWER,)),
    )
    assert [
        (entry.membership.principal_id, entry.version)
        for entry in other_runtime.list_initiative_memberships(ALPHA)
    ] == [("a%b", 1), ("ops#lead@example.com", 2), ("user-1", 3)]
    assert other_runtime.list_initiative_memberships("unknown") == ()
    assert other_runtime.list_memberships("nobody") == ()


def test_get_membership_raises_the_typed_missing_and_disabled_errors(client):
    repository = DynamoDbMembershipRepository(client, TABLE)
    member = InitiativeMembership("user-1", ALPHA, (Role.DEVELOPER,))
    repository.put_membership(member, expected_version=None)
    assert repository.get_membership("user-1", ALPHA) == member
    for principal, initiative in (("user-1", BETA), ("user-2", ALPHA), ("", ALPHA), ("u", "x#y")):
        with pytest.raises(MembershipNotFoundError):
            repository.get_membership(principal, initiative)
        assert repository.find_membership(principal, initiative) is None
    repository.put_membership(replace(member, enabled=False), expected_version=1)
    with pytest.raises(MembershipDisabledError):
        repository.get_membership("user-1", ALPHA)
    # A principal ID containing the key separator cannot read another principal's item.
    repository.put_membership(InitiativeMembership("a#b", ALPHA, ()), expected_version=None)
    with pytest.raises(MembershipNotFoundError):
        repository.get_membership("a", ALPHA)
    assert repository.list_memberships("a") == ()


def test_membership_versions_only_increase_and_stale_writes_change_nothing(client):
    repository = DynamoDbMembershipRepository(client, TABLE)
    member = InitiativeMembership("user-1", ALPHA, (Role.DEVELOPER,))
    disabled = replace(member, enabled=False)
    assert repository.put_membership(member, expected_version=None).version == 1
    assert repository.put_membership(disabled, expected_version=1).version == 2
    # Re-enabling restores the content of version 1 but never its version.
    assert repository.put_membership(member, expected_version=2).version == 3
    assert repository.find_membership("user-1", ALPHA) == VersionedMembership(member, 3)

    before = stored(client)
    for stale in (None, 1, 2, 4, 0, -1, True, "3"):
        with pytest.raises(MembershipVersionConflictError):
            repository.put_membership(disabled, expected_version=stale)
    with pytest.raises(MembershipVersionConflictError):
        repository.put_membership(InitiativeMembership("new", ALPHA, ()), expected_version=1)
    assert stored(client) == before
    assert repository.get_membership("user-1", ALPHA) == member


def test_concurrent_membership_writers_exactly_one_wins(client):
    one, two = (DynamoDbMembershipRepository(client, TABLE) for _ in range(2))
    created = InitiativeMembership("user-1", ALPHA, (Role.DEVELOPER,))
    assert one.put_membership(created, expected_version=None).version == 1
    with pytest.raises(MembershipVersionConflictError):
        two.put_membership(replace(created, roles=(Role.VIEWER,)), expected_version=None)

    # Both administrators loaded version 1; only the first edit is applied.
    seen = [repository.find_membership("user-1", ALPHA).version for repository in (one, two)]
    winner = replace(created, roles=(Role.REVIEWER,))
    assert two.put_membership(winner, expected_version=seen[1]).version == 2
    with pytest.raises(MembershipVersionConflictError):
        one.put_membership(replace(created, enabled=False), expected_version=seen[0])
    assert one.find_membership("user-1", ALPHA) == VersionedMembership(winner, 2)
    assert one.list_memberships("user-1") == (winner,)


def test_membership_storage_failures_propagate_and_damaged_items_are_refused(client):
    repository = DynamoDbMembershipRepository(client, TABLE)
    member = InitiativeMembership("user-1", ALPHA, (Role.DEVELOPER,))
    client.fail("transact_write_items")
    with pytest.raises(StoreUnavailable):
        repository.put_membership(member, expected_version=None)
    assert stored(client) == {}
    repository.put_membership(member, expected_version=None)
    for operation, call in (
        ("get_item", lambda: repository.get_membership("user-1", ALPHA)),
        ("query", lambda: repository.list_memberships("user-1")),
        ("query", lambda: repository.list_initiative_memberships(ALPHA)),
    ):
        client.fail(operation)
        with pytest.raises(StoreUnavailable):
            call()

    item = client._tables[TABLE]["items"][
        (keys.initiative_members_pk(ALPHA), keys.member_sk("user-1"))
    ]
    good = item["doc"]["S"]
    for damaged in (
        good.replace("developer", "superuser"),
        good.replace('"enabled":true', '"enabled":"yes"'),
        good.replace("user-1", "user-2"),
        good.replace("}", ',"extra":1}'),
        "not json",
    ):
        item["doc"] = {"S": damaged}
        with pytest.raises(StoreUnavailable):
            repository.get_membership("user-1", ALPHA)


def durable_console_world(monkeypatch):
    """The console test world with durable initiatives and memberships substituted."""
    client = LocalDynamoDbClient(table_definition(TABLE))

    def memberships(seed=()):
        repository = DynamoDbMembershipRepository(client, TABLE)
        for membership in seed:
            repository.put_membership(membership, expected_version=None)
        return repository

    monkeypatch.setattr(console_support, "InMemoryMembershipRepository", memberships)
    monkeypatch.setattr(
        console_support,
        "InMemoryInitiativeRepository",
        lambda: DynamoDbInitiativeRepository(client, TABLE),
    )
    return console_support.ConsoleWorld(), client


def test_console_membership_administration_runs_on_the_durable_repositories(monkeypatch):
    world, client = durable_console_world(monkeypatch)
    alpha, admin_user = console_support.ALPHA, console_support.ADMIN
    assert isinstance(world.memberships, DynamoDbMembershipRepository)
    admin = world.services.administration
    created = admin.set_member(
        SetMembership(initiative_id=alpha, principal_id="new-user", roles=("developer",)),
        admin_user,
    )
    assert created.roles == ("developer",)
    with pytest.raises(ConsoleError) as lost:
        admin.set_member(
            SetMembership(
                initiative_id=alpha,
                principal_id="new-user",
                roles=("viewer",),
                expected_etag="old",
            ),
            admin_user,
        )
    assert lost.value.code == "stale_membership"
    changed = admin.set_member(
        SetMembership(
            initiative_id=alpha,
            principal_id="new-user",
            roles=("viewer",),
            enabled=False,
            expected_etag=created.etag,
        ),
        admin_user,
    )
    assert changed.roles == ("viewer",) and changed.etag != created.etag

    # Another runtime sees the change, and authorization there denies the disabled member.
    elsewhere = DynamoDbMembershipRepository(client, TABLE)
    assert elsewhere.find_membership("new-user", alpha).version == 2
    with pytest.raises(MembershipDisabledError):
        elsewhere.get_membership("new-user", alpha)
    assert "new-user" in {
        entry.membership.principal_id for entry in elsewhere.list_initiative_memberships(alpha)
    }
    assert DynamoDbInitiativeRepository(client, TABLE).find_by_id(alpha).profile == (
        console_support.A
    )

    # A storage failure during the write is reported as unknown, never as success.
    client.fail("transact_write_items")
    with pytest.raises(ConsoleError) as failed:
        admin.set_member(
            SetMembership(initiative_id=alpha, principal_id="other-user", roles=("viewer",)),
            admin_user,
        )
    assert failed.value.code == "membership_storage_failed"
    assert elsewhere.find_membership("other-user", alpha) is None


# -- platform administrators ------------------------------------------------------------------


def test_platform_admin_bootstrap_grant_revoke_and_listing(client):
    admins = DynamoDbPlatformAdminRepository(client, TABLE, frozenset({"root-admin"}))
    other_runtime = DynamoDbPlatformAdminRepository(client, TABLE)
    assert admins.is_platform_admin("root-admin") is True
    assert other_runtime.is_platform_admin("root-admin") is False  # bootstrap is per deployment
    assert admins.is_platform_admin("alice") is False and admins.list() == ()

    admins.grant("alice")
    admins.grant("alice")  # idempotent
    admins.grant("bob#1")
    assert other_runtime.is_platform_admin("alice") is True
    assert other_runtime.is_platform_admin("bob#1") is True
    assert other_runtime.is_platform_admin("bob") is False
    assert other_runtime.list() == ("alice", "bob#1")

    other_runtime.revoke("alice")
    other_runtime.revoke("never-granted")
    assert admins.is_platform_admin("alice") is False
    assert admins.is_platform_admin("never-granted") is False
    assert admins.list() == ("bob#1",)
    admins.grant("alice")
    assert other_runtime.is_platform_admin("alice") is True

    for invalid in ("", "   ", None, 7):
        assert admins.is_platform_admin(invalid) is False
        with pytest.raises(ValueError):
            admins.grant(invalid)
    with pytest.raises(ValueError):
        DynamoDbPlatformAdminRepository(client, TABLE, frozenset({" "}))


def test_platform_admin_lookup_fails_closed_when_storage_fails(client):
    class Broken:
        def get_item(self, **kwargs):
            raise RuntimeError("secret endpoint detail")

    admins = DynamoDbPlatformAdminRepository(client, TABLE, frozenset({"root-admin"}))
    admins.grant("alice")
    client.fail("get_item")
    assert admins.is_platform_admin("alice") is False
    assert admins.is_platform_admin("alice") is True  # the injected failure was transient
    broken = DynamoDbPlatformAdminRepository(Broken(), TABLE, frozenset({"root-admin"}))
    assert broken.is_platform_admin("alice") is False
    assert broken.is_platform_admin("root-admin") is True  # trusted configuration, no read

    # A stored item that is not an explicit, matching, enabled grant is not a grant.
    key = (keys.PLATFORM_ADMINS_PK, keys.platform_admin_sk("alice"))
    item = client._tables[TABLE]["items"][key]
    for attribute, value in (("enabled", {"S": "true"}), ("principal_id", {"S": "mallory"})):
        saved, item[attribute] = item[attribute], value
        assert admins.is_platform_admin("alice") is False
        item[attribute] = saved
    client.fail("put_item")
    with pytest.raises(StoreUnavailable):
        admins.revoke("alice")
    client.fail("query")
    with pytest.raises(StoreUnavailable):
        admins.list()

    # The real authorization service denies while the lookup is failing.
    service = platform_authorizer(client)
    DynamoDbPlatformAdminRepository(client, TABLE).grant(ADMIN.subject_id)
    assert service.require(PlatformAuthorizationRequest(ADMIN)).allowed
    client.fail("get_item")
    with pytest.raises(AuthorizationDeniedError):
        service.require(PlatformAuthorizationRequest(ADMIN))


def platform_authorizer(client) -> AuthorizationService:
    policy = RolePolicy(
        (
            RoleGrant(
                Role.PLATFORM_ADMIN, admin_permissions=frozenset({AdminPermission.PLATFORM_MANAGE})
            ),
        )
    )
    return AuthorizationService(
        InMemoryMembershipRepository(),
        policy,
        InMemoryAuthorizationAuditSink(),
        platform_admins=DynamoDbPlatformAdminRepository(client, TABLE),
        clock=lambda: NOW,
    )


# -- model registry ---------------------------------------------------------------------------


def model(deployment_id="dep-a", revision=1, at=NOW, **changes) -> RegisteredModel:
    return RegisteredModel(
        spec=spec(deployment_id, **changes.pop("spec", {})),
        revision=revision,
        updated_at=at,
        **changes,
    )


def event(record: RegisteredModel, operation=RegistryOperation.REGISTER, previous=None, **changes):
    values = dict(
        deployment_id=record.deployment_id,
        operation=operation,
        actor_id="admin#1",
        occurred_at=record.updated_at,
        previous_revision=previous,
        new_revision=record.revision,
        changed_fields=("enabled", "pricing"),
        correlation_id="corr-1",
        authorization_decision_id="decision-1",
    )
    values.update(changes)
    return ModelRegistryAuditEvent(**values)


def test_model_records_and_audit_events_round_trip_exactly(client):
    repository = DynamoDbModelRegistryRepository(client, TABLE)
    other_runtime = DynamoDbModelRegistryRepository(client, TABLE)
    pricing = PricingMetadata(
        input_cost_per_million_tokens=Decimal("0.250"),
        output_cost_per_million_tokens=Decimal("15.000000000000000000001"),
        cache_read_cost_per_million_tokens=Decimal("0.03"),
        effective_date=NOW.date(),
    )
    record = model(
        "dep-b",
        at=NOW + timedelta(microseconds=123456),
        spec={"pricing": pricing, "inference_profile_id": "profile.one", "model_family": "fam"},
    )
    repository.commit(record, event(record), expected_revision=None)
    repository.commit(model("dep-a"), event(model("dep-a")), expected_revision=None)

    loaded = other_runtime.get("dep-b")
    assert loaded == record
    stored_price = loaded.spec.pricing.input_cost_per_million_tokens
    assert str(stored_price) == "0.250"
    assert str(loaded.spec.pricing.output_cost_per_million_tokens) == "15.000000000000000000001"
    assert [m.deployment_id for m in other_runtime.list_all()] == ["dep-a", "dep-b"]
    assert other_runtime.list_all() == (model("dep-a"), record)
    assert other_runtime.audit_events("dep-b") == (event(record),)
    assert other_runtime.audit_events() == (event(model("dep-a")), event(record))
    for missing in ("dep-c", "", "bad#id", "Dep A"):
        assert other_runtime.get(missing) is None
    assert other_runtime.audit_events("dep-c") == ()


def test_model_create_and_revision_conflicts_leave_record_and_audit_log_unchanged(client):
    repository = DynamoDbModelRegistryRepository(client, TABLE)
    first = model()
    repository.commit(first, event(first), expected_revision=None)
    second = model(revision=2, at=NOW + timedelta(seconds=1), enabled=True)
    repository.commit(
        second, event(second, RegistryOperation.ENABLE, previous=1), expected_revision=1
    )
    before = stored(client)

    duplicate = model(at=NOW + timedelta(seconds=2))
    with pytest.raises(DeploymentExistsError):
        repository.commit(duplicate, event(duplicate), expected_revision=None)
    stale = model(revision=2, at=NOW + timedelta(seconds=3))
    with pytest.raises(RevisionConflictError):
        repository.commit(
            stale, event(stale, RegistryOperation.DISABLE, previous=1), expected_revision=1
        )
    ahead = model(revision=4, at=NOW + timedelta(seconds=3))
    for expected in (3, "2", 2.0):
        with pytest.raises(RevisionConflictError):
            repository.commit(
                ahead,
                event(ahead, RegistryOperation.DISABLE, previous=3),
                expected_revision=expected,
            )
    absent = model("dep-z", revision=2, at=NOW + timedelta(seconds=4))
    with pytest.raises(DeploymentNotFoundError):
        repository.commit(
            absent, event(absent, RegistryOperation.ENABLE, previous=1), expected_revision=1
        )
    with pytest.raises(ValueError):
        repository.commit(model(revision=3), event(second), expected_revision=2)

    assert stored(client) == before
    assert repository.get("dep-a") == second
    assert [e.new_revision for e in repository.audit_events()] == [1, 2]


def test_model_commit_is_all_or_nothing_with_its_audit_event(client):
    repository = DynamoDbModelRegistryRepository(client, TABLE)
    first = model()
    repository.commit(first, event(first), expected_revision=None)
    before = stored(client)

    # The audit event cannot be appended (its slot is taken): the record must not change.
    second = model(revision=2, at=NOW + timedelta(seconds=1), enabled=True)
    blocking = event(second, RegistryOperation.ENABLE, previous=1)
    table = client._tables[TABLE]["items"]
    squatter = (keys.MODEL_AUDIT_PK, keys.model_audit_sk(second.updated_at, "dep-a", 2))
    table[squatter] = {"pk": {"S": squatter[0]}, "sk": {"S": squatter[1]}}
    with pytest.raises(ModelRegistryAuditError):
        repository.commit(second, blocking, expected_revision=1)
    del table[squatter]
    assert stored(client) == before and repository.get("dep-a") == first

    # Any other storage failure also leaves both untouched and exposes no client detail.
    client.fail("transact_write_items", "ProvisionedThroughputExceededException")
    with pytest.raises(StoreUnavailable) as raised:
        repository.commit(second, blocking, expected_revision=1)
    assert str(raised.value) == ""
    assert stored(client) == before

    repository.commit(second, blocking, expected_revision=1)
    assert repository.get("dep-a") == second
    assert repository.audit_events("dep-a") == (event(first), blocking)
    for operation, call in (("get_item", lambda: repository.get("dep-a")),
                            ("query", repository.list_all),
                            ("query", repository.audit_events)):  # fmt: skip
        client.fail(operation)
        with pytest.raises(StoreUnavailable):
            call()


def test_concurrent_model_writers_exactly_one_wins(client):
    one, two = (DynamoDbModelRegistryRepository(client, TABLE) for _ in range(2))
    first = model()
    one.commit(first, event(first), expected_revision=None)
    racing = model(at=NOW + timedelta(seconds=1), enabled=True)
    with pytest.raises(DeploymentExistsError):
        two.commit(racing, event(racing), expected_revision=None)

    seen = [repository.get("dep-a").revision for repository in (one, two)]
    enabled = model(revision=2, at=NOW + timedelta(seconds=2), enabled=True)
    repriced = model(revision=2, at=NOW + timedelta(seconds=3), spec={"region": "region-b"})
    two.commit(
        enabled, event(enabled, RegistryOperation.ENABLE, previous=1), expected_revision=seen[1]
    )
    with pytest.raises(RevisionConflictError):
        one.commit(
            repriced,
            event(repriced, RegistryOperation.UPDATE_METADATA, previous=1),
            expected_revision=seen[0],
        )
    assert one.get("dep-a") == enabled
    assert [e.operation for e in one.audit_events("dep-a")] == [
        RegistryOperation.REGISTER,
        RegistryOperation.ENABLE,
    ]


def test_model_audit_events_are_ordered_and_read_across_pages(client):
    repository = DynamoDbModelRegistryRepository(client, TABLE)
    expected = []
    # Committed out of time order across deployments, and enough to span several pages.
    padding = tuple(f"field-{index:04d}-{'x' * 80}" for index in range(120))
    for offset, deployment_id in ((5, "dep-b"), (1, "dep-a"), (9, "dep-c")):
        previous = None
        for revision in range(1, 41):
            record = model(
                deployment_id, revision=revision, at=NOW + timedelta(seconds=offset + revision)
            )
            operation = RegistryOperation.REGISTER if previous is None else RegistryOperation.ENABLE
            audit = event(record, operation, previous=previous, changed_fields=padding)
            repository.commit(record, audit, expected_revision=previous)
            expected.append(audit)
            previous = revision
    queries_before = sum(operation == "query" for operation, _ in client.calls)
    events = DynamoDbModelRegistryRepository(client, TABLE).audit_events()
    assert sum(operation == "query" for operation, _ in client.calls) - queries_before > 1
    assert len(events) == 120
    assert list(events) == sorted(
        expected, key=lambda e: (e.occurred_at, e.deployment_id, e.new_revision)
    )
    assert [e.new_revision for e in repository.audit_events("dep-b")] == list(range(1, 41))
    assert events[0].changed_fields == padding


def test_damaged_model_documents_are_refused_not_guessed(client):
    repository = DynamoDbModelRegistryRepository(client, TABLE)
    first = model()
    repository.commit(first, event(first), expected_revision=None)
    table = client._tables[TABLE]["items"]
    record_item = table[(keys.MODEL_REGISTRY_PK, keys.model_sk("dep-a"))]
    audit_item = table[(keys.MODEL_AUDIT_PK, keys.model_audit_sk(NOW, "dep-a", 1))]

    good = audit_item["doc"]["S"]
    for damaged in (
        good.replace('"operation":"register"', '"operation":"erase"'),
        good.replace('"new_revision":1', '"new_revision":"1"'),
        good.replace('"new_revision":1', '"new_revision":2'),
        good.replace("dep-a", "dep-b"),
        good.replace("}", ',"note":"x"}'),
        good.replace('"actor_id":"admin#1",', ""),
        good.replace("+00:00", "+01:00"),
        "[]",
    ):
        audit_item["doc"] = {"S": damaged}
        with pytest.raises(StoreUnavailable):
            repository.audit_events()
    audit_item["doc"] = {"S": good}
    assert repository.audit_events() == (event(first),)

    good = record_item["doc"]["S"]
    for damaged in (
        good.replace('"revision":1', '"revision":2'),
        good.replace("dep-a", "dep-b"),
        good.replace('"enabled":false', '"enabled":false,"secret":"x"'),
        "{}",
    ):
        record_item["doc"] = {"S": damaged}
        with pytest.raises(StoreUnavailable):
            repository.get("dep-a")
        with pytest.raises(StoreUnavailable):
            repository.list_all()


def test_model_registry_services_run_unchanged_with_reader_on_another_runtime(client):
    DynamoDbPlatformAdminRepository(client, TABLE).grant(ADMIN.subject_id)
    clock = TickingClock(datetime(2026, 12, 1, 9, tzinfo=UTC))
    admin = ModelRegistryAdmin(
        DynamoDbModelRegistryRepository(client, TABLE), platform_authorizer(client), clock=clock
    )
    reader_repository = DynamoDbModelRegistryRepository(client, TABLE)
    reader = ModelRegistryReader(reader_repository)

    with pytest.raises(AuthorizationDeniedError):
        admin.register(USER, spec("dep-a"), correlation_id="c-0")
    assert reader.list() == ()

    registered = admin.register(ADMIN, spec("dep-a"), correlation_id="c-1")
    assert reader.get("dep-a") == registered and reader.list(enabled_only=True) == ()
    with pytest.raises(DeploymentExistsError):
        admin.register(ADMIN, spec("dep-a"), correlation_id="c-2")
    enabled = admin.enable(ADMIN, "dep-a", expected_revision=1, correlation_id="c-3")
    assert reader.list(enabled_only=True) == (enabled,)
    with pytest.raises(RevisionConflictError):
        admin.disable(ADMIN, "dep-a", expected_revision=1, correlation_id="c-4")
    repriced = admin.update_metadata(
        ADMIN,
        spec("dep-a", pricing=PricingMetadata(input_cost_per_million_tokens=Decimal("1.10"))),
        expected_revision=2,
        correlation_id="c-5",
    )
    assert reader.get("dep-a") == repriced
    assert str(reader.get("dep-a").spec.pricing.input_cost_per_million_tokens) == "1.10"

    # A storage failure during commit is reported as "not applied" and nothing changes.
    client.fail("transact_write_items")
    with pytest.raises(ModelRegistryAuditError):
        admin.disable(ADMIN, "dep-a", expected_revision=3, correlation_id="c-6")
    assert reader.get("dep-a") == repriced

    events = reader_repository.audit_events("dep-a")
    assert [(e.operation.value, e.previous_revision, e.new_revision) for e in events] == [
        ("register", None, 1),
        ("enable", 1, 2),
        ("update_metadata", 2, 3),
    ]
    assert events[2].changed_fields == ("pricing",) and events[2].actor_id == ADMIN.subject_id
    assert events[1].correlation_id == "c-3" and events[1].authorization_decision_id


# -- the table as a whole ---------------------------------------------------------------------


def test_every_item_is_platform_or_initiative_scoped_and_holds_only_plain_attributes(client):
    registry = InitiativeRegistry(
        DynamoDbInitiativeRepository(client, TABLE), InMemoryRegistryEventSink()
    )
    registry.create(A)
    registry.update(ALPHA, renamed(A, "Renamed"))
    memberships = DynamoDbMembershipRepository(client, TABLE)
    memberships.put_membership(
        InitiativeMembership("ops#lead", ALPHA, (Role.DEVELOPER,)), expected_version=None
    )
    DynamoDbPlatformAdminRepository(client, TABLE).grant("root#1")
    first = model()
    DynamoDbModelRegistryRepository(client, TABLE).commit(
        first, event(first), expected_revision=None
    )

    items = stored(client)
    entities = {}
    for (pk, sk), item in items.items():
        assert pk.startswith(("INIT#", "PLATFORM#"))
        assert pk.count("#") == pk.replace("%23", "").count("#") and sk
        scope = keys.partition_initiative(pk)
        assert scope == (ALPHA if pk.startswith("INIT#") else None)
        assert all(set(value) <= {"S", "N", "BOOL"} for value in item.values())
        assert not {"gsi1pk", "gsi2pk"} & set(item)
        entities.setdefault(item["entity"]["S"], []).append(pk)
    assert {entity: sorted(set(pks)) for entity, pks in entities.items()} == {
        "initiative": [f"INIT#{ALPHA}#CONFIG"],
        "initiative_revision": [f"INIT#{ALPHA}#CONFIG"],
        "initiative_directory": ["PLATFORM#INITIATIVES"],
        "membership": [f"INIT#{ALPHA}#MEMBERS"],
        "principal_membership": ["PLATFORM#PRINCIPAL#ops%23lead"],
        "platform_admin": ["PLATFORM#ADMINS"],
        "model_deployment": ["PLATFORM#MODELS"],
        "model_registry_audit": ["PLATFORM#MODELAUDIT"],
    }
    assert len(entities["initiative_revision"]) == 2
    # Every read the adapters make is a consistent base-table read, never an index.
    DynamoDbInitiativeRepository(client, TABLE).list_all()
    memberships.get_membership("ops#lead", ALPHA)
    memberships.list_memberships("ops#lead")
    reads = [kwargs for operation, kwargs in client.calls if operation in {"get_item", "query"}]
    assert reads and all(
        kwargs.get("ConsistentRead") is True and "IndexName" not in kwargs for kwargs in reads
    )
