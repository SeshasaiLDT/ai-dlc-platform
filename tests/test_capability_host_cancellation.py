"""Review finding 5: hosted task control is bound to the authenticated owner and initiative.

Everything runs through the real ASGI boundary, the SDK request handler and task store. Only the
identity-provider validation and the model provider are doubles. Synchronization uses events.
"""

import asyncio
import contextlib

from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState, TaskStatus
from support.capability_host import INITIATIVE, HostWorld, investigation_input
from support.capability_runtime import chunk
from support.enterprise import OTHER, USER

from ai_dlc.adapters.capability_agents.tasks import PrincipalUser, principal_owner
from ai_dlc.application.authentication import (
    AuthenticationService,
    InvalidCredentialsError,
    ValidatedIdentityClaims,
)
from ai_dlc.domain.identity import Capability, InitiativeMembership, Principal, Role

BOUND = 5  # seconds: nothing in this module may wait longer


class Tokens:
    """Identity-provider edge: token -> already validated claims."""

    def __init__(self, table):
        self.table = table

    def validate(self, credential):
        claims = self.table.get(credential.value)
        if claims is None:
            raise InvalidCredentialsError()
        return ValidatedIdentityClaims(subject_id=claims[1], provider=claims[0])


class RecordingStore(InMemoryTaskStore):
    """Shared task storage; tells the test when a working task has been persisted."""

    def __init__(self):
        super().__init__()
        self.saved = asyncio.Queue()

    async def save(self, task, context):
        await super().save(task, context)
        await self.saved.put((task.id, task.status.state))


class Rig:
    def __init__(self, store=None):
        self.store = store or RecordingStore()
        self.world = HostWorld(Capability.INVESTIGATION, [])
        self.world.runtime.store.rows.append(chunk(INITIATIVE, "architecture", "x"))
        self.tokens = {
            "owner": (USER.provider, USER.subject_id),
            "peer": (OTHER.provider, OTHER.subject_id),
            "stranger": ("test", "stranger"),
            "other-idp": ("idp-b", USER.subject_id),
        }
        self.world.dependencies["authentication"] = AuthenticationService(Tokens(self.tokens))
        self.world.dependencies["task_store"] = self.store
        self.started, self.release = None, None
        self.model_calls = 0
        self.interrupted = []

    def blocking_model(self):
        self.started, self.release = asyncio.Event(), asyncio.Event()

        async def slow(role, request, *, context):
            self.model_calls += 1
            self.task_id = context.task_id
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.interrupted.append(context.task_id)
                raise
            raise AssertionError("released without a scripted reply")

        self.world.provider.invoke_model = slow

    def host(self):
        return self.world.build()

    async def start(self, token="owner"):
        """Begin a send in the background; returns (send_task, task_id) once it is persisted."""
        sent = asyncio.create_task(self.world.post(self.world.request(investigation_input()),
                                                   token=token))  # fmt: skip
        await asyncio.wait_for(self.started.wait(), BOUND)
        return sent, self.task_id

    async def cancel(self, task_id, token):
        body = {"jsonrpc": "2.0", "id": "c", "method": "CancelTask", "params": {"id": task_id}}
        return await asyncio.wait_for(self.world.post(body, token=token), BOUND)

    async def finish(self, sent):
        self.release.set()
        sent.cancel()
        await asyncio.gather(sent, return_exceptions=True)

    async def state(self, task_id, token="owner"):
        provider, subject = self.tokens[token]
        context = ServerCallContext(user=PrincipalUser(Principal(subject, provider)))
        task = await self.store.get(task_id, context)
        return None if task is None else task.status.state


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 30))


@contextlib.asynccontextmanager
async def running(rig, token="owner"):
    """Active hosted work blocked in the model provider; always released and awaited, bounded."""
    rig.blocking_model()
    rig.host()
    sent, task_id = await rig.start(token)
    try:
        yield sent, task_id
    finally:
        rig.release.set()
        sent.cancel()
        await asyncio.wait_for(asyncio.gather(sent, return_exceptions=True), BOUND)


def grant(rig, principal, initiative=INITIATIVE):
    repo = rig.world.runtime.world.memberships
    repo._records[(principal.subject_id, initiative)] = InitiativeMembership(
        principal.subject_id, initiative, (Role.DEVELOPER,)
    )


def revoke(rig, principal, initiative=INITIATIVE):
    del rig.world.runtime.world.memberships._records[(principal.subject_id, initiative)]


async def unchanged(rig, task_id, sent):
    """The victim is still working, nothing interrupted it, and its send is still pending."""
    assert await rig.state(task_id) == TaskState.TASK_STATE_WORKING
    assert rig.interrupted == [] and not sent.done()


def test_a_non_member_cannot_cancel_and_the_victim_is_untouched():
    async def scenario():
        rig = Rig()
        async with running(rig) as (sent, task_id):
            denied = await rig.cancel(task_id, "stranger")
            missing = await rig.cancel("no-such-task", "stranger")
            assert denied.status_code == missing.status_code == 404
            assert denied.json() == missing.json()  # indistinguishable from a missing task
            await unchanged(rig, task_id, sent)
            assert await rig.state(task_id, "stranger") is None

    run(scenario())


def test_another_member_of_the_same_initiative_cannot_cancel_it():
    async def scenario():
        rig = Rig()
        grant(rig, OTHER)
        async with running(rig) as (sent, task_id):
            denied = await rig.cancel(task_id, "peer")
            assert denied.status_code == 404
            await unchanged(rig, task_id, sent)

    run(scenario())


def test_identical_subjects_from_different_providers_are_distinct_owners():
    async def scenario():
        rig = Rig()
        grant(rig, USER)  # same subject id is a member whichever provider asserts it
        async with running(rig) as (sent, task_id):
            denied = await rig.cancel(task_id, "other-idp")
            assert denied.status_code == 404
            await unchanged(rig, task_id, sent)
        assert principal_owner(Principal("s", "a|b")) != principal_owner(Principal("a|b", "s"))
        assert principal_owner(Principal("s", "p")) != principal_owner(Principal("s", "q"))

    run(scenario())


def test_missing_or_invalid_credentials_cannot_cancel():
    async def scenario():
        rig = Rig()
        async with running(rig) as (sent, task_id):
            for token in (None, "forged"):
                reply = await rig.cancel(task_id, token)
                assert reply.status_code == 401
            await unchanged(rig, task_id, sent)

    run(scenario())


def test_cancellation_rechecks_current_membership_and_initiative():
    async def scenario():
        rig = Rig()
        async with running(rig) as (sent, task_id):
            revoke(rig, USER)  # membership ended after the task started
            denied = await rig.cancel(task_id, "owner")
            assert denied.status_code == 404
            await unchanged(rig, task_id, sent)
            grant(rig, USER)

    run(scenario())


def test_a_task_in_another_initiative_cannot_be_cancelled():
    async def scenario():
        rig = Rig()
        rig.host()
        provider, subject = rig.tokens["owner"]
        owner = Principal(subject, provider)
        task = Task(
            id="foreign",
            context_id="ctx",
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )
        context = ServerCallContext(
            user=PrincipalUser(owner), state={"initiative_id": "some-other-initiative"}
        )
        await rig.world.host.tasks.save(task, context)
        denied = await rig.cancel("foreign", "owner")  # the owner, but not a member there
        assert denied.status_code == 404
        assert await rig.state("foreign") == TaskState.TASK_STATE_WORKING

    run(scenario())


def test_the_owner_cancels_active_local_work_and_it_is_interrupted():
    async def scenario():
        rig = Rig()
        async with running(rig) as (sent, task_id):
            reply = await rig.cancel(task_id, "owner")
            assert reply.status_code == 200
            assert reply.json()["result"]["status"]["state"] == "TASK_STATE_CANCELED"
            done = await asyncio.wait_for(sent, BOUND)
            assert done.json()["result"]["task"]["status"]["state"] == "TASK_STATE_CANCELED"
            assert rig.interrupted == [task_id]  # asyncio cancellation reached the provider call
            assert await rig.state(task_id) == TaskState.TASK_STATE_CANCELED
            again = await rig.cancel(task_id, "owner")  # repeated: deterministic, no change
            assert again.status_code == 409
            assert await rig.state(task_id) == TaskState.TASK_STATE_CANCELED

    run(scenario())


def test_the_owner_cancels_a_stored_task_through_a_fresh_host_with_shared_storage():
    async def scenario():
        rig = Rig()
        async with running(rig) as (sent, task_id):
            second = rig.world.build()  # a new host instance over the same task storage
            assert second.tasks is not None
            denied = await rig.cancel(task_id, "stranger")
            assert denied.status_code == 404  # ownership survives the new instance
            peer = await rig.cancel(task_id, "other-idp")
            assert peer.status_code == 404
            await unchanged(rig, task_id, sent)
            reply = await rig.cancel(task_id, "owner")  # no local work here: stored task
            assert reply.status_code == 200
            assert await rig.state(task_id) == TaskState.TASK_STATE_CANCELED
            # Cancellation was requested through shared state; the first instance's in-flight
            # model call is not proven stopped by this (documented limitation).
            assert reply.json()["result"]["status"]["state"] == "TASK_STATE_CANCELED"

    run(scenario())


def test_cancelling_after_completion_is_deterministic_and_changes_nothing():
    async def scenario():
        rig = Rig()
        async with running(rig) as (sent, task_id):
            rig.release.set()
            finished = await asyncio.wait_for(sent, BOUND)
            terminal = finished.json()["result"]["task"]["status"]["state"]
            late = await rig.cancel(task_id, "owner")
            assert late.status_code == 409
            assert late.json() == {"error": "task_not_cancelable"}
            assert TaskState.Name(await rig.state(task_id)) == terminal
            second = await rig.cancel(task_id, "owner")
            assert second.json() == late.json()

    run(scenario())
