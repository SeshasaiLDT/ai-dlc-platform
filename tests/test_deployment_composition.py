"""The AWS deployment composition, end to end over local doubles (AIDLC-88, AIDLC-89).

See ``support/deployment.py`` for exactly what is real and what is a double. Nothing here
contacts AWS; a passing run says the wiring is right, not that a staging account is.
"""

import asyncio
import base64
import json

import httpx
import pytest
from support.capability_runtime import tool_step
from support.deployment import (
    DB_PASSWORD,
    INITIATIVE,
    Identity,
    StagingWorld,
    api_event,
    final_step,
    step,
)

from ai_dlc.adapters.orchestrator.lambda_handler import LambdaAdapter
from ai_dlc.deployment.config import DeploymentConfigError, load_config
from ai_dlc.deployment.seed import parse_seed
from ai_dlc.domain.identity import Capability

pytestmark = pytest.mark.contract


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """Structured telemetry goes to stdout in a deployment; keep test output readable."""
    import logging

    monkeypatch.setattr("ai_dlc.deployment.control_plane._stdout_line", lambda line: None)
    monkeypatch.setattr(logging.getLogger("ai_dlc.trace"), "disabled", True)


@pytest.fixture
def world(tmp_path):
    return StagingWorld(tmp_path)


def get(app, path, **headers):
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://host.test") as client:
            return await client.get(path, headers=headers)

    return asyncio.run(run())


# -- the browser path: API Gateway event -> Lambda adapter -> control plane -> hosted agent ------


def test_a_task_runs_through_the_lambda_adapter_to_a_hosted_agent(world):
    status, listed = world.call("initiative.list", {})
    assert status == 200 and [item["initiative_id"] for item in listed["items"]] == [INITIATIVE]

    ref = world.task(step("investigation"))
    # The drive is handed off; the caller is told what is true now, not that it finished.
    status, answered = world.call("task.resume", ref)
    assert status == 200 and answered["task"]["state"] == "waiting"
    assert len(world.detached) == 1 and world.bedrock.prompts == []

    assert world.run_detached() == 1
    status, done = world.call("task.status", ref)
    assert status == 200 and done["task"]["state"] == "completed", done
    result = done["execution"]["steps"][0]["result"]
    assert result["agent_id"] == "investigation-agent"
    assert result["output"]["evidence"][0]["source_id"] == "architecture"
    # The governance layer chose a registered deployment; the adapter called that model.
    assert set(world.bedrock.models) == {"model-a.v1"}


def test_a_two_step_plan_runs_through_two_hosted_agents(world):
    ref = world.task(step("investigation"), step("change_impact", dependencies=["investigation"]))
    world.call("task.resume", ref)
    world.run_detached()
    _, done = world.call("task.status", ref)
    assert done["task"]["state"] == "completed", done
    assert [item["result"]["agent_id"] for item in done["execution"]["steps"]] == [
        "investigation-agent",
        "change-impact-agent",
    ]


def test_the_detached_event_carries_only_the_request_and_the_callers_own_token(world):
    ref = world.task(step("investigation"))
    token = world.identity.token("dana")
    world.adapter(api_event("task.resume", ref, token))
    (event,) = world.detached
    assert set(event) == {"aidlcDetached", "headers", "body"}
    assert event["headers"] == {"authorization": f"Bearer {token}"}
    assert json.loads(event["body"]) == {"operation": "task.resume", "request": ref}


def test_a_resume_the_caller_may_not_make_is_refused_before_anything_is_handed_off(world):
    ref = world.task(step("investigation"))
    viewer = world.call("task.resume", ref, subject="vic")
    stranger = world.call("task.resume", ref, subject="mallory")
    anonymous = world.adapter(api_event("task.resume", ref, None))
    assert viewer[0] in (403, 404) and stranger[0] == 403 and anonymous["statusCode"] == 401
    assert world.detached == [] and world.bedrock.prompts == []


def test_a_failed_hand_off_is_reported_and_nothing_is_started(tmp_path):
    world = StagingWorld(tmp_path)

    def broken(event):
        raise RuntimeError("lambda:InvokeFunction denied for arn:aws:lambda:...")

    adapter = LambdaAdapter(world.app, detach=broken, detached={"task.resume": "task.status"})
    ref = world.task(step("investigation"))
    response = adapter(api_event("task.resume", ref, world.identity.token("dana")))
    assert response["statusCode"] == 503
    assert json.loads(response["body"]) == {"error": "execution_dispatch_unavailable"}
    assert world.call("task.status", ref)[1]["task"]["state"] == "waiting"
    assert world.bedrock.prompts == []


def test_a_detached_drive_that_fails_raises_for_the_lambda_failure_path(world):
    event = {
        "aidlcDetached": True,
        "headers": {"authorization": f"Bearer {world.identity.token('dana')}"},
        "body": json.dumps(
            {"operation": "artifact.list", "request": {"initiative_id": INITIATIVE}}
        ),
    }
    assert world.adapter(event) is None  # a 4xx is a finished answer, not a platform failure
    broken = LambdaAdapter(_Always(503))
    with pytest.raises(RuntimeError, match="status 503") as raised:
        broken({"aidlcDetached": True, "headers": {}, "body": "{}"})
    assert "Bearer" not in str(raised.value)


class _Always:
    def __init__(self, status):
        self.status = status

    async def __call__(self, scope, receive, send):
        await send({"type": "http.response.start", "status": self.status, "headers": []})
        await send({"type": "http.response.body", "body": b'{"error":"x_unavailable"}'})


# -- the adapter is only a transport ------------------------------------------------------------


def test_the_adapter_forwards_health_and_refuses_what_is_not_an_http_api_event(world):
    ping = dict(api_event(None, None, None), rawPath="/ping", body="")
    ping["requestContext"] = {"http": {"method": "GET", "path": "/ping"}}
    assert json.loads(world.adapter(ping)["body"]) == {"status": "Healthy"}
    assert world.adapter(dict(ping, rawPath="/other"))["statusCode"] == 404
    for event in (
        {"version": "1.0", "httpMethod": "POST", "path": "/invocations"},
        {"Records": [{"eventSource": "aws:sqs"}]},
        "not an event",
        dict(api_event("initiative.list", {}, "t"), isBase64Encoded=True, body="!!not-base64!!"),
        dict(api_event("initiative.list", {}, "t"), body="x" * 1_048_577),
    ):
        assert world.adapter(event)["statusCode"] == 400


def test_the_adapter_decodes_a_base64_body_and_never_caches_a_response(world):
    event = api_event("initiative.list", {}, world.identity.token("dana"))
    event.update(body=base64.b64encode(event["body"].encode()).decode(), isBase64Encoded=True)
    response = world.adapter(event)
    assert response["statusCode"] == 200
    assert response["headers"]["cache-control"] == "no-store"
    assert "x-request-id" in response["headers"]


def test_identity_attached_by_the_gateway_is_ignored_the_host_validates_the_token(world):
    forged = api_event("initiative.list", {}, None)
    forged["requestContext"]["authorizer"] = {"jwt": {"claims": {"sub": "dana"}}}
    forged["headers"]["x-amzn-oidc-identity"] = "dana"
    assert world.adapter(forged)["statusCode"] == 401
    wrong_key = world.identity.token("dana", key=Identity().key)
    assert world.call("initiative.list", {}, token=wrong_key)[0] == 401


# -- authorization still decides, in the deployed composition ------------------------------------


def test_membership_and_roles_from_the_seed_decide_what_a_caller_can_do(world):
    assert world.call("initiative.list", {}, subject="mallory")[1]["items"] == []
    assert (
        world.call(
            "workspace.create", {"initiative_id": INITIATIVE, "name": "W"}, subject="mallory"
        )[0]
        == 403
    )
    ref = world.task(step("investigation"))
    assert world.call("task.status", ref, subject="mallory")[0] == 403


def test_operations_whose_stores_are_process_local_are_not_wired(world):
    for operation, request in (
        ("membership.list", {"initiative_id": INITIATIVE}),
        ("initiative.get", {"initiative_id": INITIATIVE}),
        ("approval.list", {"initiative_id": INITIATIVE}),
    ):
        status, body = world.call(operation, request)
        assert status == 503 and body["error"].endswith("_not_configured"), (operation, body)


# -- all five hosted agents -----------------------------------------------------------------------


def test_every_capability_host_serves_the_agentcore_a2a_contract(world):
    assert set(world.hosts) == set(Capability)
    for capability, host in world.hosts.items():
        assert get(host.app, "/ping").json() == {"status": "Healthy"}
        card = get(host.app, "/.well-known/agent-card.json").json()
        assert card["supportedInterfaces"][0]["url"].endswith(".agents.test/")
        assert capability.value.replace("_", "-") in card["supportedInterfaces"][0]["url"]
        # The card is public; the endpoint is not.
        assert asyncio.run(_post(host.app, "/", {})).status_code == 401


async def _post(app, path, body, **headers):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://host.test") as client:
        return await client.post(path, json=body, headers=headers)


def test_an_agent_the_hosting_layer_reports_unhealthy_is_neither_planned_nor_dispatched(
    tmp_path,
):
    world = StagingWorld(tmp_path)
    ref = world.task(step("investigation"))  # planned and admitted while healthy
    world.health[Capability.INVESTIGATION] = "unhealthy"
    world.app._monitor._due = 0  # the next request observes health again
    world.call("task.resume", ref)
    world.run_detached()
    _, done = world.call("task.status", ref)
    assert done["task"]["state"] != "completed" and world.bedrock.prompts == []

    _, workspace = world.call("workspace.create", {"initiative_id": INITIATIVE, "name": "X"})
    base = {"initiative_id": INITIATIVE, "workspace_id": workspace["workspace_id"]}
    _, task = world.call("task.create", {**base, "title": "T"})
    plan = {**base, "task_id": task["task_id"], "steps": [step("investigation")]}
    assert world.call("task.submit_plan", plan) == (404, {"error": "agent_not_found"})


def test_a_health_probe_that_cannot_answer_counts_as_unhealthy(tmp_path):
    world = StagingWorld(tmp_path)

    def broken(capability):
        raise RuntimeError("control plane unreachable")

    world.app._monitor._probe = broken
    _, workspace = world.call("workspace.create", {"initiative_id": INITIATIVE, "name": "X"})
    base = {"initiative_id": INITIATIVE, "workspace_id": workspace["workspace_id"]}
    _, task = world.call("task.create", {**base, "title": "T"})
    plan = {**base, "task_id": task["task_id"], "steps": [step("investigation")]}
    assert world.call("task.submit_plan", plan) == (404, {"error": "agent_not_found"})


def test_agents_whose_connectors_are_missing_fail_closed_and_never_claim_the_work(tmp_path):
    """Git is granted here so the request reaches the hosts; the connectors still do not exist."""
    inputs = {
        "code_analysis": {"objective": "map the callers"},
        "implementation": {"objective": "add a retry", "repository_id": "travel-api"},
        "verification": {
            "objective": "verify the change",
            "subject_artifact_id": "a" * 32,
            "acceptance_criteria": [{"criterion_id": "c1", "statement": "it works"}],
        },
    }
    outcomes = {}
    for capability, fields in inputs.items():
        world = StagingWorld(tmp_path / capability, developer_permissions=("git.read", "git.write"))
        world.bedrock.script = [
            tool_step("workspace_prepare", repository_id="travel-api"),
            final_step(summary="done"),
        ]
        ref = world.task(step(capability, **fields))
        world.call("task.resume", ref)
        world.run_detached()
        _, done = world.call("task.status", ref)
        outcomes[capability] = (done["execution"]["steps"][0], len(world.bedrock.prompts))

    analysis, _ = outcomes["code_analysis"]
    # It answers, and says plainly that it read nothing: no evidence, the source refused.
    assert analysis["result"]["output"]["evidence"] == []
    assert [item["status"] for item in analysis["result"]["output"]["sources"]] == ["denied"]
    for capability in ("implementation", "verification"):
        outcome, model_calls = outcomes[capability]
        assert outcome["state"] == "failed" and outcome["result"]["output"] is None
        assert model_calls == 0


def test_a_capability_whose_tool_permission_is_not_granted_is_not_even_planned(world):
    """The example seed grants no Git permission while Git is not connected."""
    _, workspace = world.call("workspace.create", {"initiative_id": INITIATIVE, "name": "W"})
    base = {"initiative_id": INITIATIVE, "workspace_id": workspace["workspace_id"]}
    _, task = world.call("task.create", {**base, "title": "T"})
    status, body = world.call(
        "task.submit_plan",
        {**base, "task_id": task["task_id"], "steps": [step("code_analysis", objective="x")]},
    )
    assert (status, body) == (404, {"error": "agent_not_found"})


# -- secrets stay behind the adapter ---------------------------------------------------------------


def test_connection_details_reach_only_the_database_driver(world, capsys):
    ref = world.task(step("investigation"))
    world.call("task.resume", ref)
    world.run_detached()
    _, done = world.call("task.status", ref)
    assert world.postgres.logins == [("aidlc_reader", DB_PASSWORD)]
    everything = json.dumps(done) + "\n".join(world.bedrock.prompts) + capsys.readouterr().out
    for secret in (DB_PASSWORD, "db.internal.test", "aidlc_reader", "shared-vector"):
        assert secret not in everything
    # Tokens are credentials too: neither logs nor results repeat one.
    assert "eyJ" not in everything


# -- configuration ------------------------------------------------------------------------------


def test_configuration_is_strict_and_errors_name_variables_not_values(world):
    with pytest.raises(DeploymentConfigError, match="AIDLC_DEPLOY_TYPO"):
        load_config({**world.environ, "AIDLC_DEPLOY_TYPO": "x"})
    bad = {**world.environ, "AIDLC_DEPLOY_OIDC_ISSUER": "http://plain.example/secret-path"}
    with pytest.raises(DeploymentConfigError) as raised:
        load_config(bad)
    assert "AIDLC_DEPLOY_OIDC_ISSUER" in str(raised.value)
    assert "secret-path" not in str(raised.value)
    with pytest.raises(DeploymentConfigError):
        load_config(
            {**world.environ, "AIDLC_DEPLOY_AGENT_ENDPOINTS": '{"investigation":"http://x/"}'}
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("connection_alias", "db.internal.example.com"),
        ("connection_alias", "arn:aws:secretsmanager:us-east-1:111122223333:secret:x"),
        ("connection_alias", "postgresql://user:pw@host/db"),
        ("table", "chunks; DROP TABLE chunks"),
        ("namespace", "public.other"),
    ],
)
def test_a_seed_cannot_carry_an_endpoint_a_locator_or_sql(world, field, value):
    document = world.seed.model_dump(mode="json")
    document["resource_bindings"][0]["details"][field] = value
    seed = parse_seed(json.dumps(document))
    with pytest.raises(ValueError):
        seed.resource_bindings[0].typed()


def test_a_seed_that_names_an_undefined_initiative_does_not_start(world):
    from ai_dlc.deployment.platform import build_platform

    document = world.seed.model_dump(mode="json")
    document["memberships"][0]["initiative_id"] = "someone-elses"
    with pytest.raises(ValueError, match="does not define"):
        build_platform(world.config, parse_seed(json.dumps(document)), world.clients)


def test_a_resume_that_could_only_fail_out_of_sight_is_refused_instead_of_queued(world):
    _, workspace = world.call("workspace.create", {"initiative_id": INITIATIVE, "name": "W"})
    base = {"initiative_id": INITIATIVE, "workspace_id": workspace["workspace_id"]}
    _, task = world.call("task.create", {**base, "title": "T"})
    ref = {**base, "task_id": task["task_id"]}

    never_started = world.call("task.resume", ref)
    assert never_started[0] == 409 and never_started[1]["error"] == "execution_required"

    started = world.task(step("investigation"))
    event = api_event("task.resume", started, world.identity.token("dana"))
    event["body"] = json.dumps({**json.loads(event["body"]), "extra": True})
    malformed = world.adapter(event)
    assert malformed["statusCode"] == 400
    assert world.detached == [] and world.bedrock.prompts == []
