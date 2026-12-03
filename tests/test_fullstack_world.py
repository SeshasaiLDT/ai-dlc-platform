"""The full-stack composition used by the browser suite, driven over HTTP without a browser."""

import asyncio

import httpx
import pytest
from support.fullstack import INITIATIVE, FullStack, token_for

pytestmark = pytest.mark.contract


class Client:
    def __init__(self, stack, subject):
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=stack.app),
            base_url="http://platform",
            headers={"Authorization": f"Bearer {token_for(subject)}"},
        )

    async def call(self, operation, request):
        response = await self.http.post(
            "/invocations", json={"operation": operation, "request": request}
        )
        return response.status_code, response.json()


def test_a_guided_task_runs_through_a_hosted_agent():
    async def scenario():
        stack = FullStack()
        dana = Client(stack, "dana")
        status, workspace = await dana.call(
            "workspace.create", {"initiative_id": INITIATIVE, "name": "W"}
        )
        assert status == 200, workspace
        base = {"initiative_id": INITIATIVE, "workspace_id": workspace["workspace_id"]}
        _, task = await dana.call("task.create", {**base, "title": "Investigate"})
        ref = {**base, "task_id": task["task_id"]}
        step = {
            "step_id": "investigation",
            "capability": "investigation",
            "dependencies": [],
            "invocation": {"input": {"objective": "why is confirmation slow?"}},
            "expected_output": {"type": "object"},
        }
        status, planned = await dana.call("task.submit_plan", {**ref, "steps": [step]})
        assert status == 200, planned
        status, started = await dana.call("task.start", ref)
        assert status == 200, started
        status, done = await dana.call("task.resume", ref)
        return status, done, stack

    status, done, stack = asyncio.run(scenario())
    assert status == 200, done
    import json as _j

    print(_j.dumps(done["execution"]["steps"], default=str))
    assert done["task"]["state"] == "completed", done
    assert stack.models.calls == ["investigation", "investigation"]


async def ready(stack, subject="dana", name="W"):
    client = Client(stack, subject)
    _, workspace = await client.call(
        "workspace.create", {"initiative_id": INITIATIVE, "name": name}
    )
    base = {"initiative_id": INITIATIVE, "workspace_id": workspace["workspace_id"]}
    _, task = await client.call("task.create", {**base, "title": "T"})
    return client, {**base, "task_id": task["task_id"]}


def test_auto_routes_free_text_and_a_named_workflow_then_the_plan_runs():
    async def scenario():
        stack = FullStack()
        dana = Client(stack, "dana")
        free = await dana.call(
            "route.resolve", {"initiative_id": INITIATIVE, "content": "why is booking slow?"}
        )
        named = await dana.call(
            "route.resolve",
            {"initiative_id": INITIATIVE, "content": "x", "workflow_ids": ["triage"]},
        )
        denied = await Client(stack, "finn").call(
            "route.resolve", {"initiative_id": INITIATIVE, "content": "x"}
        )
        return free, named, denied

    free, named, denied = asyncio.run(scenario())
    assert free[1]["outcome"] == "routed" and free[1]["source"] == "classifier", free
    assert named[1]["workflow_id"] == "triage" and named[1]["source"] == "deterministic", named
    assert denied[0] == 403 or denied[1]["outcome"] == "denied", denied


def test_a_pending_approval_is_decided_by_a_reviewer_and_not_by_a_developer():
    async def scenario():
        stack = FullStack()
        dana, ref = await ready(stack)
        approval_id = stack.seed_approval(ref["workspace_id"], ref["task_id"])
        casey, vic = Client(stack, "casey"), Client(stack, "vic")
        listed = await casey.call("approval.list", {"initiative_id": INITIATIVE})
        viewed = await casey.call(
            "approval.get", {"initiative_id": INITIATIVE, "approval_id": approval_id}
        )
        refused = await dana.call(
            "approval.approve",
            {"initiative_id": INITIATIVE, "approval_id": approval_id, "expected_version": 1},
        )
        viewer = await vic.call(
            "approval.reject",
            {"initiative_id": INITIATIVE, "approval_id": approval_id, "expected_version": 1},
        )
        decided = await casey.call(
            "approval.approve",
            {"initiative_id": INITIATIVE, "approval_id": approval_id, "expected_version": 1},
        )
        return listed, viewed, refused, viewer, decided

    listed, viewed, refused, viewer, decided = asyncio.run(scenario())
    assert listed[0] == 200 and len(listed[1]["items"]) == 1
    assert viewed[1]["can_decide"] is True and viewed[1]["task"]["task_id"]
    assert refused[0] == 403 and viewer[0] == 403, (refused, viewer)
    assert decided[0] == 200 and decided[1]["status"] == "approved", decided


def test_a_configuration_is_validated_activated_and_listed_by_an_admin_only():
    async def scenario():
        stack = FullStack()
        ada, dana = Client(stack, "ada"), Client(stack, "dana")
        current = await ada.call("initiative.get", {"initiative_id": INITIATIVE})
        profile = current[1]["profile"]
        profile["initiative"]["description"] = "Changed in the browser suite"
        request = {"initiative_id": INITIATIVE, "profile": profile}
        validated = await ada.call("initiative.validate", request)
        activated = await ada.call(
            "initiative.activate", {**request, "expected_revision": current[1]["revision"]}
        )
        history = await ada.call("initiative.revisions", {"initiative_id": INITIATIVE})
        refused = await dana.call(
            "initiative.activate", {**request, "expected_revision": activated[1]["revision"]}
        )
        return validated, activated, history, refused

    validated, activated, history, refused = asyncio.run(scenario())
    assert validated[0] == 200 and not [
        f for f in validated[1]["findings"] if f["severity"] == "error"
    ]
    assert activated[0] == 200, activated
    assert [item["revision"] for item in history[1]["items"]][0] == activated[1]["revision"]
    assert refused[0] == 403


def test_an_administrator_can_list_and_change_members_of_the_composed_stack():
    async def scenario():
        ada = Client(FullStack(), "ada")
        status, listed = await ada.call("membership.list", {"initiative_id": INITIATIVE})
        assert status == 200, listed
        dana = next(m for m in listed["items"] if m["principal_id"] == "dana")
        change = {
            "initiative_id": INITIATIVE,
            "principal_id": "dana",
            "roles": ["developer", "reviewer"],
            "enabled": True,
            "expected_etag": dana["etag"],
        }
        status, saved = await ada.call("membership.set", change)
        assert status == 200, saved
        assert saved["roles"] == ["developer", "reviewer"] and saved["audit_recorded"] is True
        status, refused = await ada.call("membership.set", change)
        assert (status, refused["error"]) == (409, "stale_membership")

    asyncio.run(scenario())
