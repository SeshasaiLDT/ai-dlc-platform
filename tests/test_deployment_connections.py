"""The deployed composition with durable configuration: connections end to end.

Real: configuration parsing, the durable stores over the DynamoDB double, the control plane
behind the Lambda adapter, connection administration, the live GitHub probe and adapter, the
gateway target function's composition and the one-use invocation registry. Doubles: the AWS
client edges, the identity provider's key, and GitHub (``httpx.MockTransport`` over fixtures).
"""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from support.deployment import ENVIRONMENT, INITIATIVE, StagingWorld

from ai_dlc.adapters.gateway.transport import AgentCoreGatewayTransport, GatewayTransportError
from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection
from ai_dlc.deployment.agents import build_agent_dependencies
from ai_dlc.deployment.config import DeploymentConfigError, load_config
from ai_dlc.deployment.gateway_target import build_gateway_target
from ai_dlc.deployment.platform import build_platform
from ai_dlc.domain.identity import Principal

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "providers" / "github"
TOKEN = "ghp-canary-not-a-real-token"
SECRET = f"aidlc/{ENVIRONMENT}/connections/git-repository/github-main"
POLICIES = """
tool_policies:
  - {initiative_id: travel-platform, tool: git, operation: read_repository, effect: allow}
  - {initiative_id: travel-platform, tool: git, operation: list_branches, effect: require_approval}
"""
DURABLE = {
    "AIDLC_DEPLOY_CONFIGURATION_STORE": "dynamodb",
    "AIDLC_DEPLOY_PLATFORM_ADMINS": "root",
    "AIDLC_DEPLOY_CONNECTION_HOSTS": "api.github.com",
    "AIDLC_DEPLOY_GATEWAY_URL": "https://gateway.test/mcp",
    "AIDLC_DEPLOY_GATEWAY_ID": "gateway-1",
    "AIDLC_DEPLOY_GATEWAY_TARGETS": json.dumps(
        {"Jira": "target-jira", "ServiceNow": "target-snow", "RemoteGit": "target-git"}
    ),
    "AIDLC_DEPLOY_INVOCATION_TABLE": "aidlc-staging-invocations",
}


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    import logging

    monkeypatch.setattr("ai_dlc.deployment.control_plane._stdout_line", lambda line: None)
    monkeypatch.setattr(logging.getLogger("ai_dlc.trace"), "disabled", True)


class GitHub:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str]] = []
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            (request.method, request.url.path, request.headers.get("authorization", ""))
        )
        assert request.url.host == "api.github.com"
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "Bad credentials"})
        name = {
            "/orgs/example-org": "org.json",
            "/orgs/example-org/repos": "org_repos.json",
            "/repos/example-org/travel-api/branches": "branches.json",
        }.get(request.url.path, "repository.json")
        return httpx.Response(200, json=json.loads((FIXTURES / name).read_text()))

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


class Invocations:
    """The invocation table: its own key schema, so its own double."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def put_item(self, *, TableName, Item, ConditionExpression):  # noqa: N803
        key = Item["reference_hash"]["S"]
        if key in self.items:
            raise RuntimeError("ConditionalCheckFailedException")
        self.items[key] = Item

    def delete_item(self, *, TableName, Key, ReturnValues):  # noqa: N803
        found = self.items.pop(Key["reference_hash"]["S"], None)
        return {"Attributes": found} if found else {}


ACCESS: list[tuple[str, str, str | None, str | None]] = []


def _partitions(method: str, kwargs: dict) -> list[tuple[str, str | None]]:
    """(partition key, index) of every item a call to the operational table touches."""
    if method == "get_item" or method == "delete_item" or method == "update_item":
        return [(kwargs["Key"]["pk"]["S"], None)]
    if method == "put_item":
        return [(kwargs["Item"]["pk"]["S"], None)]
    if method == "query":
        return [(kwargs["ExpressionAttributeValues"][":h"]["S"], kwargs.get("IndexName"))]
    if method == "transact_write_items":
        found = []
        for operation in kwargs["TransactItems"]:
            ((kind, body),) = operation.items()
            key = body.get("Key") or body["Item"]
            found.append((key["pk"]["S"], None))
        return found
    raise AssertionError(f"unrecorded DynamoDB call {method}")


class Clients:
    """The world's AWS clients, with the invocation table routed to its own double.

    Every call to the operational table is recorded as (method, table, partition, index), so
    the IAM policy of a target function can be checked against what the code really does."""

    def __init__(self, dynamodb, invocations: Invocations) -> None:
        self._dynamodb, self._invocations = dynamodb, invocations

    def _record(self, method: str, kwargs: dict) -> None:
        table = kwargs.get("TableName")
        if table == DURABLE["AIDLC_DEPLOY_INVOCATION_TABLE"]:
            return
        if method == "transact_write_items":
            table = kwargs["TransactItems"][0][next(iter(kwargs["TransactItems"][0]))]["TableName"]
        for partition, index in _partitions(method, kwargs):
            ACCESS.append((method, table, partition, index))

    def get_item(self, **kwargs):
        self._record("get_item", kwargs)
        return self._dynamodb.get_item(**kwargs)

    def query(self, **kwargs):
        self._record("query", kwargs)
        return self._dynamodb.query(**kwargs)

    def transact_write_items(self, **kwargs):
        self._record("transact_write_items", kwargs)
        return self._dynamodb.transact_write_items(**kwargs)

    def update_item(self, **kwargs):
        self._record("update_item", kwargs)
        return self._dynamodb.update_item(**kwargs)

    def __getattr__(self, name):
        return getattr(self._dynamodb, name)

    def put_item(self, **kwargs):
        if kwargs["TableName"] == DURABLE["AIDLC_DEPLOY_INVOCATION_TABLE"]:
            return self._invocations.put_item(**kwargs)
        self._record("put_item", kwargs)
        return self._dynamodb.put_item(**kwargs)

    def delete_item(self, **kwargs):
        if kwargs["TableName"] == DURABLE["AIDLC_DEPLOY_INVOCATION_TABLE"]:
            return self._invocations.delete_item(**kwargs)
        self._record("delete_item", kwargs)
        return self._dynamodb.delete_item(**kwargs)


@pytest.fixture
def github():
    return GitHub()


@pytest.fixture
def world(tmp_path, github, monkeypatch):
    import support.deployment as deployment

    render = deployment.render_seed

    def seeded(*args, **kwargs):
        path = render(*args, **kwargs)
        text = path.read_text().replace(
            "  - role: reviewer\n    tool_permissions: [artifact.read]",
            "  - role: reviewer\n    tool_permissions: [artifact.read]\n"
            "    admin_permissions: [initiative.approval.manage]",
        )
        assert "initiative.approval.manage" in text
        path.write_text(text + POLICIES)
        return path

    monkeypatch.setattr(deployment, "render_seed", seeded)
    world = StagingWorld(
        tmp_path,
        environ=DURABLE,
        developer_permissions=("git.read",),
        http_clients=github.client,
    )
    world.secrets.rotate(
        SECRET,
        {
            "token": TOKEN,
            "allowed_initiatives": [INITIATIVE],
            "allowed_hosts": ["api.github.com"],
        },
    )
    return world


CREATE = {
    "connection_id": "github-main",
    "provider_id": "github",
    "display_name": "GitHub",
    "settings": {"base_url": "https://api.github.com", "owner": "example-org"},
    "secret_ref": SECRET,
    "access": "read_only",
    "initiatives": [INITIATIVE],
}
ASSIGN = {
    "initiative_id": INITIATIVE,
    "connection_id": "github-main",
    "logical_resource_id": "travel-api",
    "access": "read_only",
    "target": {"owner": "example-org", "repository": "travel-api"},
}


def connect(world):
    assert world.call("connection.create", CREATE, subject="root")[0] == 200
    status, tested = world.call("connection.test", {"connection_id": "github-main"}, subject="root")
    assert (status, tested["health"], tested["last_error"]) == (200, "healthy", None)
    status, assigned = world.call("connection.assign", ASSIGN, subject="root")
    assert status == 200, assigned
    return assigned


def test_only_the_bootstrapped_administrator_administers_the_platform(world):
    assert world.call("platform.access", {}, subject="root")[1] == {"platform_admin": True}
    assert world.call("platform.access", {}, subject="dana")[1] == {"platform_admin": False}
    for operation, request in (
        ("connection.create", CREATE),
        ("connection.list", {}),
        ("model.available", {}),
        ("audit.platform", {}),
    ):
        assert world.call(operation, request, subject="dana")[0] == 403, operation
    # The only connection is the one migrated from the seed's knowledge binding.
    listed = world.call("connection.list", {}, subject="root")[1]["items"]
    assert [(item["connection_id"], item["provider_id"]) for item in listed] == [
        ("shared-vector", "pgvector")
    ]


def test_a_connection_is_created_validated_against_the_provider_and_assigned(world, github):
    assigned = connect(world)
    assert assigned["connection_id"] == "github-main" and assigned["access"] == "read_only"
    # The live check went to the provider with the secret's token, and nowhere else.
    assert github.requests[0] == ("GET", "/orgs/example-org", f"Bearer {TOKEN}")
    status, targets = world.call(
        "connection.targets", {"connection_id": "github-main"}, subject="root"
    )
    assert status == 200 and targets["items"]
    body = json.dumps(
        [
            world.call("connection.list", {}, subject="root")[1],
            world.call("audit.platform", {}, subject="root")[1],
        ]
    )
    assert TOKEN not in body and "github-main" in body


def test_a_refused_credential_is_reported_without_the_providers_words(world, github):
    assert world.call("connection.create", CREATE, subject="root")[0] == 200
    github.status = 401
    _, tested = world.call("connection.test", {"connection_id": "github-main"}, subject="root")
    assert (tested["health"], tested["last_error"]) == ("unhealthy", "credential_rejected")
    assert "Bad credentials" not in json.dumps(tested)


def test_configuration_survives_a_cold_start_and_the_seed_never_overwrites_it(world):
    connect(world)
    before = world.call("model.list", {}, subject="root")[1]
    # Another execution environment: a fresh composition over the same durable state.
    rebuilt = build_platform(world.config, world.seed, world.clients, jwks=world.identity.jwks)
    world.platform = rebuilt
    adapter = world.environment()
    listed = world.call("connection.list", {}, subject="root", adapter=adapter)[1]["items"]
    assert [item["connection_id"] for item in listed] == ["github-main", "shared-vector"]
    assignments = world.call(
        "connection.assignments", {"initiative_id": INITIATIVE}, subject="root", adapter=adapter
    )[1]
    assert "travel-api" in {item["logical_resource_id"] for item in assignments["items"]}
    after = world.call("model.list", {}, subject="root", adapter=adapter)[1]
    # Seeded deployments were registered once: same revisions, not re-registered.
    assert [(i["spec"]["deployment_id"], i["revision"]) for i in after["items"]] == [
        (i["spec"]["deployment_id"], i["revision"]) for i in before["items"]
    ]
    assert len(after["items"]) == len(world.seed.model_deployments)


def test_seed_mode_still_refuses_connection_administration(tmp_path):
    seeded = StagingWorld(tmp_path, environ={"AIDLC_DEPLOY_PLATFORM_ADMINS": "root"})
    for operation in ("connection.list", "model.list", "initiative.onboard"):
        status, body = seeded.call(operation, {}, subject="root")
        assert status == 503 and body["error"].endswith("_not_configured"), (operation, body)


def test_gateway_and_admin_settings_are_validated(world):
    for name, value in (
        ("AIDLC_DEPLOY_CONFIGURATION_STORE", "files"),
        ("AIDLC_DEPLOY_CONNECTION_HOSTS", "https://api.github.com"),
        ("AIDLC_DEPLOY_GATEWAY_URL", "http://gateway.test"),
        ("AIDLC_DEPLOY_GATEWAY_TARGETS", '{"Other": "x"}'),
        ("AIDLC_DEPLOY_GATEWAY_TARGET", "Confluence"),
    ):
        with pytest.raises(DeploymentConfigError) as error:
            load_config({**world.environ, name: value})
        assert name in str(error.value) and value not in str(error.value)


# -- an enterprise tool call: runtime -> Gateway -> target function -> GitHub ----------------


class Loopback:
    """The Gateway hop: AgentCore's documented metadata around a Lambda invoke."""

    def __init__(self, target) -> None:
        self.target, self.events = target, []

    def invoke(self, tool_name, arguments, *, context, message_id):
        metadata = {
            "bedrockAgentCoreMessageVersion": "1.0",
            "bedrockAgentCoreGatewayId": "gateway-1",
            "bedrockAgentCoreTargetId": "target-git",
            "bedrockAgentCoreAwsRequestId": "aws-request-1",
            "bedrockAgentCoreMcpMessageId": message_id,
            "bedrockAgentCoreToolName": f"RemoteGit___{tool_name}",
        }
        self.events.append(dict(arguments))
        aws_context = SimpleNamespace(client_context=SimpleNamespace(custom=metadata))
        return self.target.invoke(dict(arguments), aws_context)


def gateway(world, github, monkeypatch):
    clients = replace(world.clients, dynamodb=Clients(world.clients.dynamodb, Invocations()))
    config = load_config({**world.environ, "AIDLC_DEPLOY_GATEWAY_TARGET": "RemoteGit"})
    platform = build_platform(
        config, world.seed, clients, jwks=world.identity.jwks, bootstrap=False
    )
    loopback = Loopback(build_gateway_target(platform, client_factory=github.client))
    runtime = build_agent_dependencies(platform, gateway_transport=loopback).gateway_runtime
    context = platform.contexts.resolve(
        AuthenticatedRuntimeSelection(Principal("dana", "oidc"), INITIATIVE, ENVIRONMENT, "trace-1")
    )
    return runtime, context, loopback


def test_a_tool_call_reaches_the_provider_only_through_the_gateway_target(
    world, github, monkeypatch
):
    connect(world)
    runtime, context, loopback = gateway(world, github, monkeypatch)
    github.requests.clear()
    result = runtime.invoke(
        "git_remote_get_repository", {"repository_id": "travel-api"}, context=context
    )
    assert (result["outcome"], result["data"]["default_branch"]) == ("success", "main"), result
    assert github.requests == [("GET", "/repos/example-org/travel-api", f"Bearer {TOKEN}")]
    # What crossed the Gateway: the arguments and an opaque reference; no credential.
    assert TOKEN not in json.dumps(loopback.events)
    # The reference is single-use: the same event replayed is refused.
    with pytest.raises(PermissionError):
        loopback.target.invoke(
            loopback.events[0],
            SimpleNamespace(client_context=SimpleNamespace(custom={})),
        )


def test_a_disabled_connection_stops_tool_calls_at_the_target(world, github, monkeypatch):
    connect(world)
    revision = world.call("connection.get", {"connection_id": "github-main"}, subject="root")[1][
        "revision"
    ]
    assert (
        world.call(
            "connection.set_status",
            {"connection_id": "github-main", "enabled": False, "expected_revision": revision},
            subject="root",
        )[0]
        == 200
    )
    runtime, context, _ = gateway(world, github, monkeypatch)
    github.requests.clear()
    result = runtime.invoke(
        "git_remote_get_repository", {"repository_id": "travel-api"}, context=context
    )
    assert result["outcome"] != "success" and result.get("data") is None, result
    assert result["error"]["code"], result
    assert github.requests == []


def test_an_approval_gated_tool_runs_only_with_a_durable_approval_checked_at_the_target(
    world, github, monkeypatch
):
    """Tool policy says ``require_approval``. The target function, not the runtime, decides:
    it reads the approval from the shared durable store a reviewer decided it in."""
    from ai_dlc.application.tool_policy import GitOperation, GitTarget, ToolPolicyRequest
    from ai_dlc.deployment.approvals import approval_repository, approval_service
    from ai_dlc.domain.identity import InitiativeMembership, Role

    connect(world)
    runtime, context, loopback = gateway(world, github, monkeypatch)
    platform = world.platform
    dana = Principal("dana", "oidc")
    call = ("git_remote_list_branches", {"repository_id": "travel-api"})

    def invoke(approval_id=None):
        selected = platform.contexts.resolve(
            AuthenticatedRuntimeSelection(
                dana, INITIATIVE, ENVIRONMENT, "trace-2", approval_id=approval_id
            )
        )
        github.requests.clear()
        return runtime.invoke(*call, context=selected)

    # No approval, and an approval id that names nothing: denied before any provider call.
    for named in (None, "no-such-approval"):
        denied = invoke(named)
        assert denied["outcome"] != "success" and github.requests == [], denied

    # The control plane's side of the same store: requested, then decided by another person.
    service = approval_service(platform, approval_repository(platform))
    profile = platform.initiatives.get(INITIATIVE).profile
    record = service.request_approval(
        ToolPolicyRequest(dana, INITIATIVE, GitOperation.LIST_BRANCHES, GitTarget("travel-api")),
        profile=profile,
        request_key="task-7:list-branches",
        initiative_revision=context.initiative_revision,
    )
    pending = invoke(record.approval_id)
    assert pending["outcome"] != "success" and github.requests == [], pending

    platform.memberships.put_membership(
        InitiativeMembership("rita", INITIATIVE, (Role.REVIEWER,)), expected_version=None
    )
    service.approve(
        record.approval_id,
        Principal("rita", "oidc"),
        profile=profile,
        expected_version=record.version,
    )
    # A fresh target function (another execution environment) sees the decision.
    runtime, _, _ = gateway(world, github, monkeypatch)
    approved = invoke(record.approval_id)
    assert approved["outcome"] == "success", approved
    assert [request[:2] for request in github.requests] == [
        ("GET", "/repos/example-org/travel-api/branches")
    ]
    # The approval is for that operation on that repository only.
    github.requests.clear()
    other = runtime.invoke(
        "git_remote_list_branches",
        {"repository_id": "another-repository"},
        context=platform.contexts.resolve(
            AuthenticatedRuntimeSelection(
                dana, INITIATIVE, ENVIRONMENT, "trace-3", approval_id=record.approval_id
            )
        ),
    )
    assert other["outcome"] != "success" and github.requests == []
    # A machine identity cannot decide an approval.
    second = service.request_approval(
        ToolPolicyRequest(dana, INITIATIVE, GitOperation.LIST_BRANCHES, GitTarget("travel-api")),
        profile=profile,
        request_key="task-8:list-branches",
        initiative_revision=context.initiative_revision,
    )
    with pytest.raises(Exception):  # noqa: B017, PT011
        service.approve(
            second.approval_id,
            Principal("rita", "service-account"),
            profile=profile,
            expected_version=second.version,
        )


def test_a_target_function_reads_the_gateway_identifiers_from_its_parameter():
    from ai_dlc.deployment.config import DeploymentConfigError
    from ai_dlc.deployment.gateway_target import gateway_environment

    stored = {
        "gateway_url": "https://gw-1.gateway.test/mcp",
        "gateway_id": "gw-1",
        "gateway_targets": {"Jira": "t-1", "ServiceNow": "t-2", "RemoteGit": "t-3"},
        "invocation_table": "invocations",
    }
    environ = {"AIDLC_DEPLOY_GATEWAY_PARAMETER": "/aidlc/staging/enterprise-gateway"}
    asked = []

    def get(name):
        asked.append(name)
        return json.dumps(stored)

    merged = gateway_environment(environ, get)
    assert asked == ["/aidlc/staging/enterprise-gateway"]
    assert merged["AIDLC_DEPLOY_GATEWAY_ID"] == "gw-1"
    assert json.loads(merged["AIDLC_DEPLOY_GATEWAY_TARGETS"]) == stored["gateway_targets"]
    assert merged["AIDLC_DEPLOY_INVOCATION_TABLE"] == "invocations"
    # No parameter named: the environment is used as it is and nothing is fetched.
    assert gateway_environment({"X": "1"}, lambda name: 1 / 0) == {"X": "1"}
    # Anything unexpected in the parameter is a configuration error naming only the setting.
    for broken in ({**stored, "seed_uri": "s3://elsewhere"}, {"gateway_id": "gw-1"}, [], "x"):
        with pytest.raises(DeploymentConfigError) as error:
            gateway_environment(environ, lambda name, broken=broken: json.dumps(broken))
        assert "elsewhere" not in str(error.value)
    with pytest.raises(DeploymentConfigError):
        gateway_environment(environ, lambda name: 1 / 0)


# -- the MCP transport ---------------------------------------------------------------------


def transport(handler):
    return AgentCoreGatewayTransport(
        "https://gateway.test/mcp",
        sign=lambda method, url, body: {"authorization": "AWS4-HMAC-SHA256 signed"},
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )


CONTEXT = SimpleNamespace(timeout_seconds=5)


def test_the_transport_sends_one_signed_mcp_call_and_returns_the_structured_result():
    seen = []

    def handler(request):
        seen.append(request)
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": {"ok": 1}}},
        )

    result = transport(handler).invoke(
        "jira_get_issue", {"issue_key": "EX-1"}, context=CONTEXT, message_id="m-1"
    )
    assert result == {"ok": 1}
    sent = json.loads(seen[0].content)
    assert sent["method"] == "tools/call"
    assert sent["params"] == {"name": "Jira___jira_get_issue", "arguments": {"issue_key": "EX-1"}}
    assert seen[0].headers["authorization"].startswith("AWS4-HMAC-SHA256")


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx.Response(403, json={"message": "secret-detail"}), "gateway_denied"),
        (httpx.Response(302, headers={"location": "https://evil.test/"}), "gateway_unavailable"),
        (httpx.Response(200, json={"jsonrpc": "2.0", "id": "other", "result": {}}),
         "gateway_malformed_response"),
        (httpx.Response(200, json={"jsonrpc": "2.0", "id": "m-1", "error": {"message": "x"}}),
         "gateway_rejected"),
        (httpx.Response(200, json={"jsonrpc": "2.0", "id": "m-1", "result": {"isError": True}}),
         "gateway_tool_error"),
        (httpx.Response(200, content=b"x" * (3 * 1024 * 1024)), "gateway_malformed_response"),
    ],
)  # fmt: skip
def test_the_transport_fails_closed_and_content_free(response, code):
    with pytest.raises(GatewayTransportError) as error:
        transport(lambda request: response).invoke(
            "git_remote_get_repository", {}, context=CONTEXT, message_id="m-1"
        )
    assert str(error.value) == code


def test_the_transport_reads_an_event_stream_reply_and_text_content():
    text = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "m-1",
            "result": {"content": [{"type": "text", "text": '{"ok": 2}'}]},
        }
    )
    stream = httpx.Response(
        200,
        content=f"event: message\ndata: {text}\n\n",
        headers={"content-type": "text/event-stream"},
    )
    assert transport(lambda request: stream).invoke(
        "servicenow_get_record", {}, context=CONTEXT, message_id="m-1"
    ) == {"ok": 2}
    with pytest.raises(GatewayTransportError):
        transport(lambda request: stream).invoke("other_tool", {}, context=CONTEXT, message_id="m")


def target_policy():
    """The partition-key patterns the Terraform grants a Gateway target function, by statement."""
    import re

    text = (
        Path(__file__).resolve().parents[1] / "infrastructure/terraform/platform/connections.tf"
    ).read_text()
    found = {}
    for name in ("configuration", "approval", "audit"):
        block = re.search(rf"target_{name}_partitions\s*=\s*\[(.*?)\]", text, re.S)
        found[name] = re.findall(r'"([^"]+)"', block.group(1))
    return found


def test_everything_a_target_function_does_in_the_operational_table_is_inside_its_iam_grant(
    world, github, monkeypatch
):
    """Run the real target code (allowed, denied and approved tool calls) against the recording
    table double, then check every item it touched against the policy Terraform grants."""
    from fnmatch import fnmatchcase

    from ai_dlc.application.tool_policy import GitOperation, GitTarget, ToolPolicyRequest
    from ai_dlc.deployment.approvals import approval_repository, approval_service
    from ai_dlc.domain.identity import InitiativeMembership, Role

    connect(world)
    runtime, context, _ = gateway(world, github, monkeypatch)
    platform = world.platform
    dana = Principal("dana", "oidc")
    service = approval_service(platform, approval_repository(platform))
    profile = platform.initiatives.get(INITIATIVE).profile
    record = service.request_approval(
        ToolPolicyRequest(dana, INITIATIVE, GitOperation.LIST_BRANCHES, GitTarget("travel-api")),
        profile=profile,
        request_key="task-9:list-branches",
        initiative_revision=context.initiative_revision,
    )
    platform.memberships.put_membership(
        InitiativeMembership("rita", INITIATIVE, (Role.REVIEWER,)), expected_version=None
    )
    service.approve(
        record.approval_id,
        Principal("rita", "oidc"),
        profile=profile,
        expected_version=record.version,
    )
    runtime, _, _ = gateway(world, github, monkeypatch)  # a cold target function

    def selection(approval_id=None):
        return platform.contexts.resolve(
            AuthenticatedRuntimeSelection(
                dana, INITIATIVE, ENVIRONMENT, "trace-9", approval_id=approval_id
            )
        )

    ACCESS.clear()  # from here on, only what the target function does
    outcomes = [
        runtime.invoke(
            "git_remote_get_repository", {"repository_id": "travel-api"}, context=selection()
        ),
        runtime.invoke(
            "git_remote_list_branches", {"repository_id": "travel-api"}, context=selection()
        ),
        runtime.invoke(
            "git_remote_list_branches",
            {"repository_id": "travel-api"},
            context=selection(record.approval_id),
        ),
        runtime.invoke(
            "git_remote_list_branches",
            {"repository_id": "travel-api"},
            context=selection("no-such-approval"),
        ),
    ]
    assert [item["outcome"] == "success" for item in outcomes] == [True, False, True, False]

    policy = target_policy()
    reads = policy["configuration"] + policy["approval"]
    touched = set(ACCESS)
    assert touched
    for method, _table, partition, index in touched:
        assert index is None, (method, partition)  # no index is granted
        if method in {"get_item", "query"}:
            assert any(fnmatchcase(partition, pattern) for pattern in reads), (method, partition)
        else:
            # The only write is an audit event, to an audit partition.
            assert method == "put_item", (method, partition)
            assert any(fnmatchcase(partition, pattern) for pattern in policy["audit"]), partition
    # What the grant is for, and nothing broader, was exercised.
    assert {m for m, *_ in touched} == {"get_item", "put_item"}
    seen = {partition.replace(INITIATIVE, "<initiative>") for _, _, partition, _ in touched}
    assert any(item.endswith("#CONFIG") for item in seen)
    assert any(item.endswith("#MEMBERS") for item in seen)
    assert any("#TOOLAPPROVAL#" in item for item in seen)
    assert any("#AUDIT#" in item for item in seen)
