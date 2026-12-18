"""Onboarding against the durable repository: one transaction, one administrator.

Review finding: a failed or concurrent onboarding must preserve the originally authorized
administrator assignment. These run the console service over the DynamoDB adapters (the
in-process double, which enforces conditions and transactions as the service does).
"""

from threading import Barrier, Thread

import pytest
from support.console import ALPHA, ROOT, TABLE, ConsoleWorld

from ai_dlc.adapters.dynamodb.table import StoreUnavailable
from ai_dlc.application.console.admin import OnboardInitiative
from ai_dlc.application.console.errors import ConsoleError
from ai_dlc.domain.identity import Role


@pytest.fixture
def world():
    return ConsoleWorld(durable_configuration=True)


def request(world, administrator="gamma-admin", **changes):
    document = world.initiatives.get(ALPHA).profile.model_dump(mode="json")
    document["initiative"] = {**document["initiative"], "id": "gamma", "name": "Gamma"}
    return OnboardInitiative(
        initiative_id="gamma", profile=document, administrator_id=administrator, **changes
    )


def code(call):
    with pytest.raises(ConsoleError) as raised:
        call()
    return raised.value.code


def items(world):
    table = world.client._tables[TABLE]["items"]
    return {key: value for key, value in table.items() if "gamma" in repr(key)}


def administrators(world):
    return sorted(
        record.membership.principal_id
        for record in world.memberships.list_initiative_memberships("gamma")
        if Role.INITIATIVE_ADMIN in record.membership.roles
    )


def test_the_initiative_and_its_administrator_are_written_together(world):
    admin = world.services.administration
    result = admin.onboard(request(world), ROOT)
    assert (result.created, result.administrator_id) == (True, "gamma-admin")
    assert world.initiatives.get("gamma").current_revision == 1
    assert administrators(world) == ["gamma-admin"]
    # Both sides of the membership: the administrator can see their initiative.
    assert [m.initiative_id for m in world.memberships.list_memberships("gamma-admin")] == ["gamma"]


class FailingClient:
    """Fails the next transaction, before or after it is applied."""

    def __init__(self, inner, *, applied: bool):
        self._inner, self._applied, self.armed = inner, applied, True

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def transact_write_items(self, **kwargs):
        if not self.armed:
            return self._inner.transact_write_items(**kwargs)
        self.armed = False
        if self._applied:
            self._inner.transact_write_items(**kwargs)
        raise TimeoutError("no answer")


def failing(world, *, applied):
    client = FailingClient(world.client, applied=applied)
    world.onboarding._table._client = client
    return client


def test_a_failed_write_leaves_nothing_behind_for_anyone_to_claim(world):
    admin = world.services.administration
    failing(world, applied=False)
    assert code(lambda: admin.onboard(request(world), ROOT)) == "configuration_storage_failed"
    assert items(world) == {}
    with pytest.raises(Exception):  # noqa: B017, PT011 - the registry's own not-found error
        world.initiatives.get("gamma")
    assert administrators(world) == []
    # There is no half-made initiative, so a later request is a plain first onboarding and
    # names whoever that request authorizes.
    assert admin.onboard(request(world, "other-admin"), ROOT).administrator_id == "other-admin"
    assert administrators(world) == ["other-admin"]


def test_a_write_whose_answer_was_lost_keeps_the_administrator_it_named(world):
    admin = world.services.administration
    failing(world, applied=True)
    assert code(lambda: admin.onboard(request(world), ROOT)) == "configuration_storage_failed"
    stored = items(world)
    assert administrators(world) == ["gamma-admin"]
    # Someone else cannot use the uncertain outcome to name a different administrator.
    assert code(lambda: admin.onboard(request(world, "mallory"), ROOT)) == "initiative_exists"
    assert items(world) == stored and administrators(world) == ["gamma-admin"]
    # Recovery: the same request again reports the onboarding as done, writing nothing.
    again = admin.onboard(request(world), ROOT)
    assert (again.created, again.administrator_id, again.revision) == (True, "gamma-admin", 1)
    assert items(world) == stored
    actions = [action for action, _ in world.audit_actions("initiative", "gamma", None)]
    assert actions.count("initiative.onboarding_failed") == 2


@pytest.mark.parametrize("attempt", range(5))
def test_of_concurrent_onboardings_exactly_one_administrator_is_assigned(world, attempt):
    admin = world.services.administration
    names = [f"admin-{index}" for index in range(6)]
    barrier, outcomes = Barrier(len(names)), {}

    def run(name):
        barrier.wait()
        try:
            outcomes[name] = admin.onboard(request(world, name), ROOT).administrator_id
        except ConsoleError as refused:
            outcomes[name] = refused.code

    threads = [Thread(target=run, args=(name,)) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [name for name in names if outcomes[name] == name]
    assert len(winners) == 1, outcomes
    assert {outcomes[name] for name in names if name not in winners} == {"initiative_exists"}
    assert administrators(world) == winners
    for name in names:
        listed = world.memberships.list_memberships(name)
        assert bool(listed) is (name in winners)


def test_concurrent_identical_requests_all_report_the_one_onboarding(world):
    admin = world.services.administration
    barrier, outcomes = Barrier(4), []

    def run():
        barrier.wait()
        try:
            outcomes.append(admin.onboard(request(world), ROOT).administrator_id)
        except ConsoleError as refused:
            outcomes.append(refused.code)

    threads = [Thread(target=run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes == ["gamma-admin"] * 4
    assert administrators(world) == ["gamma-admin"]
    assert world.memberships.find_membership("gamma-admin", "gamma").version == 1


def test_a_membership_left_by_anything_else_blocks_onboarding_instead_of_being_adopted(world):
    """Defence in depth: the transaction is conditional on every item, not only the first."""
    from ai_dlc.domain.identity import InitiativeMembership

    world.memberships.put_membership(
        InitiativeMembership("squatter", "gamma", (Role.INITIATIVE_ADMIN,)),
        expected_version=None,
    )
    admin = world.services.administration
    assert code(lambda: admin.onboard(request(world, "squatter"), ROOT)) == "initiative_exists"
    with pytest.raises(Exception):  # noqa: B017, PT011
        world.initiatives.get("gamma")


def test_an_unreadable_store_is_a_storage_error_not_a_second_onboarding(world):
    admin = world.services.administration
    admin.onboard(request(world), ROOT)

    def down(*args, **kwargs):
        raise StoreUnavailable

    world.memberships.find_membership = down
    assert code(lambda: admin.onboard(request(world), ROOT)) == "membership_storage_failed"
