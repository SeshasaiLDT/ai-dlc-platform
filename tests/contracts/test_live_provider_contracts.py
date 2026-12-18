"""Offline contracts for the live provider adapters, against recorded-shape responses.

Every request goes through ``httpx.MockTransport``; the contract conftest fails any test that
opens a socket. Fixtures under ``tests/fixtures/providers`` are trimmed provider response
bodies with invented organisations, people and identifiers.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from ai_dlc.adapters.connections.http import MAX_RESPONSE_BYTES
from ai_dlc.adapters.connections.probes import (
    BitbucketProbe,
    GitHubProbe,
    GitLabProbe,
    JiraProbe,
    ServiceNowProbe,
    attach_live_probes,
)
from ai_dlc.adapters.git_remote.bitbucket import BitbucketCloudProvider
from ai_dlc.adapters.git_remote.github import GitHubProvider
from ai_dlc.adapters.git_remote.gitlab import GitLabProvider
from ai_dlc.adapters.git_remote.live import LiveGitProviderRegistry
from ai_dlc.adapters.jira.cloud import JiraCloudProvider, from_adf, to_adf
from ai_dlc.adapters.secrets.in_memory import InMemorySecretStore
from ai_dlc.adapters.servicenow.table_api import TABLES, ServiceNowTableProvider
from ai_dlc.application.connections.catalog import default_catalog
from ai_dlc.application.connections.models import (
    ERROR_CODES,
    AccessMode,
    Connection,
    ConnectionStatus,
    endpoint_fingerprint,
)
from ai_dlc.application.connections.ports import ConnectionEndpoint, ProbeFailure
from ai_dlc.application.connections.runtime import ConnectionRuntime
from ai_dlc.application.git_remote.models import (
    BranchInfo,
    CreateBranchRequest,
    CreatePullRequestRequest,
    GetBranchRequest,
    GetPullRequestRequest,
    GetRemoteDiffRequest,
    GetRepositoryRequest,
    GitErrorCode,
    ListBranchesRequest,
    PullRequestInfo,
    RepositoryInfo,
    UpdateBranchRequest,
    UpdatePullRequestRequest,
)
from ai_dlc.application.git_remote.ports import GitProviderContext, GitProviderFailure
from ai_dlc.application.jira.models import (
    AddJiraCommentRequest,
    CreateJiraIssueRequest,
    GetJiraIssueRequest,
    JiraErrorCode,
    SearchJiraIssuesRequest,
    TransitionJiraIssueRequest,
    UpdateJiraIssueRequest,
)
from ai_dlc.application.jira.ports import JiraProviderContext, JiraProviderFailure
from ai_dlc.application.resource_bindings.models import (
    GitRepositoryBinding,
    JiraBinding,
    ResourceType,
    ServiceNowBinding,
)
from ai_dlc.application.secrets import ConnectionSecret, ConnectionSecrets, CredentialRejected
from ai_dlc.application.servicenow.models import (
    AddServiceNowCommentRequest,
    CreateServiceNowRecordRequest,
    GetServiceNowRecordRequest,
    JournalChannel,
    RecordType,
    SearchServiceNowRecordsRequest,
    ServiceNowErrorCode,
    UpdateServiceNowRecordRequest,
)
from ai_dlc.application.servicenow.ports import (
    ServiceNowProviderContext,
    ServiceNowProviderFailure,
)
from ai_dlc.domain.initiative.enums import GitProvider

pytestmark = pytest.mark.contract

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "providers"
INITIATIVE = "initiative-a"
CORRELATION = "corr-123"
TOKEN = "live-token-canary-7f3"
ROTATED = "live-token-canary-rotated-2b9"
BODY_CANARY = "upstream-body-canary-91"
A, B, C = "a" * 40, "b" * 40, "c" * 40
SYS_ID = "0123456789abcdef0123456789abcdef"
REPO = "billing-service"
NOW = datetime(2024, 5, 1, tzinfo=UTC)


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


def reply(status: int = 200, body=None, *, headers=None, content: bytes | None = None):
    def make(request: httpx.Request) -> httpx.Response:
        if content is not None:
            return httpx.Response(status, content=content, headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    return make


def fixture(path: str, status: int = 200, **changes):
    body = load(path)
    if changes:
        body = {**body, **changes}
    return reply(status, body)


def failing(exc: Exception):
    def make(request: httpx.Request) -> httpx.Response:
        raise exc

    return make


def path_of(request: httpx.Request) -> str:
    return request.url.raw_path.decode("ascii").split("?", 1)[0]


def query_of(request: httpx.Request) -> dict[str, str]:
    return dict(request.url.params)


def sent(request: httpx.Request):
    return json.loads(request.content)


class Connections:
    """The smallest ConnectionRepository: a dict."""

    def __init__(self) -> None:
        self.items: dict[str, Connection] = {}

    def insert(self, connection: Connection) -> None:
        self.items[connection.connection_id] = connection

    def find(self, connection_id: str) -> Connection | None:
        return self.items.get(connection_id)

    def list_all(self) -> tuple[Connection, ...]:
        return tuple(self.items.values())

    def replace(self, connection: Connection, *, expected_revision: int) -> None:
        self.items[connection.connection_id] = connection


@dataclass(frozen=True)
class Spec:
    provider_id: str
    resource_type: ResourceType
    settings: dict[str, str]
    secret: dict[str, str]
    authorization: str
    build: Callable
    context: Callable
    failure: type[Exception]
    codes: type
    rejected: str
    read: Callable
    read_route: tuple[str, str, str]
    write: Callable


def _git_context(provider: GitProvider):
    return lambda alias: GitProviderContext(
        GitRepositoryBinding(provider, alias, "example-org", "billing"),
        CORRELATION,
        5.0,
        INITIATIVE,
    )


def _git_spec(provider: GitProvider, build, base_url: str, read_path: str, name: str) -> Spec:
    return Spec(
        provider_id=provider.value,
        resource_type=ResourceType.GIT_REPOSITORY,
        settings={"base_url": base_url, "owner": "example-org"},
        secret={"token": TOKEN},
        authorization=f"Bearer {TOKEN}",
        build=build,
        context=_git_context(provider),
        failure=GitProviderFailure,
        codes=GitErrorCode,
        rejected="INVALID_ARGUMENT",
        read=lambda p, c: p.get_repository(c, GetRepositoryRequest(repository_id=REPO)),
        read_route=("GET", read_path, f"{name}/repository.json"),
        write=lambda p, c: p.create_pull_request(
            c,
            CreatePullRequestRequest(
                repository_id=REPO,
                base_branch="main",
                head_branch="feature/login",
                title="Add login flow",
            ),
        ),
    )


def _basic(username: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


SPECS = {
    "github": _git_spec(
        GitProvider.GITHUB,
        GitHubProvider,
        "https://api.github.com",
        "/repos/example-org/billing",
        "github",
    ),
    "gitlab": _git_spec(
        GitProvider.GITLAB,
        GitLabProvider,
        "https://gitlab.example.com",
        "/api/v4/projects/example-org%2Fbilling",
        "gitlab",
    ),
    "bitbucket": _git_spec(
        GitProvider.BITBUCKET,
        BitbucketCloudProvider,
        "https://api.bitbucket.org",
        "/2.0/repositories/example-org/billing",
        "bitbucket",
    ),
    "jira": Spec(
        provider_id="jira",
        resource_type=ResourceType.JIRA,
        settings={"base_url": "https://example.atlassian.net"},
        secret={"username": "svc@example.com", "token": TOKEN},
        authorization=_basic("svc@example.com", TOKEN),
        build=JiraCloudProvider,
        context=lambda alias: JiraProviderContext(
            JiraBinding(alias, "example-site"), CORRELATION, 5.0, INITIATIVE
        ),
        failure=JiraProviderFailure,
        codes=JiraErrorCode,
        rejected="MALFORMED_UPSTREAM_RESPONSE",
        read=lambda p, c: p.get_issue(c, GetJiraIssueRequest(project_key="EX", issue_key="EX-7")),
        read_route=("GET", "/rest/api/3/issue/EX-7", "jira/issue.json"),
        write=lambda p, c: p.add_comment(
            c, AddJiraCommentRequest(project_key="EX", issue_key="EX-7", body="Deployed.")
        ),
    ),
    "servicenow": Spec(
        provider_id="servicenow",
        resource_type=ResourceType.SERVICENOW,
        settings={"base_url": "https://example.service-now.com"},
        secret={"username": "svc.integration", "password": TOKEN},
        authorization=_basic("svc.integration", TOKEN),
        build=ServiceNowTableProvider,
        context=lambda alias: ServiceNowProviderContext(
            ServiceNowBinding(alias, "example-instance"), CORRELATION, 5.0, INITIATIVE
        ),
        failure=ServiceNowProviderFailure,
        codes=ServiceNowErrorCode,
        rejected="MALFORMED_UPSTREAM_RESPONSE",
        read=lambda p, c: p.get_record(
            c,
            GetServiceNowRecordRequest(
                scope_id="incident", record_type=RecordType.INCIDENT, record_id=SYS_ID
            ),
        ),
        read_route=("GET", f"/api/now/table/incident/{SYS_ID}", "servicenow/incident.json"),
        write=lambda p, c: p.create_record(
            c,
            CreateServiceNowRecordRequest(
                scope_id="incident", record_type=RecordType.INCIDENT, short_description="Outage"
            ),
        ),
    ),
}
OTHER_PROVIDER = {
    "github": "gitlab",
    "gitlab": "bitbucket",
    "bitbucket": "github",
    "jira": "servicenow",
    "servicenow": "jira",
}


class World:
    """One connection, its secret, a scripted upstream and the adapter under test."""

    def __init__(
        self,
        name: str,
        *,
        access: AccessMode = AccessMode.READ_WRITE,
        status: ConnectionStatus = ConnectionStatus.ENABLED,
        initiatives: tuple[str, ...] = (INITIATIVE,),
        connection_provider: str | None = None,
        secret: dict[str, str] | None = None,
    ) -> None:
        self.spec = spec = SPECS[name]
        self.alias = f"{name}-main"
        self.secret_name = (
            f"aidlc/test/connections/{spec.resource_type.value.replace('_', '-')}/{self.alias}"
        )
        # Every secret names the one host it may be sent to, as an operator writes it.
        host = httpx.URL(spec.settings["base_url"]).host
        bound = lambda document: {"allowed_hosts": [host], **document}  # noqa: E731
        self.store = InMemorySecretStore({self.secret_name: bound(secret or spec.secret)})
        rotate = self.store.rotate
        self.store.rotate = lambda name, document: rotate(name, bound(document))
        self.connections = Connections()
        self.connections.insert(
            Connection(
                connection_id=self.alias,
                provider_id=connection_provider or spec.provider_id,
                display_name="Example",
                settings=spec.settings,
                secret_ref=self.secret_name,
                access=access,
                initiatives=frozenset(initiatives),
                status=status,
                # Tested by an administrator: an untested connection is never used.
                validated_endpoint=endpoint_fingerprint(
                    connection_provider or spec.provider_id, spec.settings
                ),
                revision=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        self.runtime = ConnectionRuntime(
            self.connections,
            ConnectionSecrets(self.store, environment="test"),
            # The self-managed GitLab host is one this deployment approved.
            default_catalog(allowed_hosts=("gitlab.example.com",)),
        )
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], list] = {}
        self.provider = spec.build(self.runtime, self.client)
        self.context = spec.context(self.alias)

    def client(self) -> httpx.Client:
        # Deliberately permissive: the HTTP boundary must refuse redirects on its own.
        return httpx.Client(transport=httpx.MockTransport(self.handle), follow_redirects=True)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, path_of(request))
        if key not in self.routes:
            raise AssertionError(f"unexpected request {key}")
        responders = self.routes[key]
        return (responders.pop(0) if len(responders) > 1 else responders[0])(request)

    def route(self, method: str, path: str, *responders) -> World:
        self.routes[(method, path)] = list(responders)
        return self

    def route_read(self, responder=None) -> World:
        method, path, name = self.spec.read_route
        return self.route(method, path, responder or fixture(name))

    def read(self):
        return self.spec.read(self.provider, self.context)

    def write(self):
        return self.spec.write(self.provider, self.context)

    def calls(self) -> list[tuple[str, str]]:
        return [(request.method, path_of(request)) for request in self.requests]


@pytest.fixture(params=sorted(SPECS))
def name(request) -> str:
    return request.param


def assert_content_free(exc: BaseException, *hidden: str) -> None:
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        rendered = repr(exc) + str(exc) + repr(exc.args) + repr(getattr(exc, "__dict__", {}))
        for value in (TOKEN, ROTATED, BODY_CANARY, "example.", *hidden):
            assert value not in rendered
        exc = exc.__cause__ or exc.__context__


# --- the shared outbound contract -----------------------------------------------------------


def test_request_carries_credential_in_a_header_and_never_in_the_url(name):
    world = World(name).route_read()
    world.read()
    request = world.requests[-1]
    method, path, _ = world.spec.read_route
    assert (request.method, path_of(request)) == (method, path)
    assert request.url.scheme == "https"
    assert f"https://{request.url.host}" == world.spec.settings["base_url"]
    assert request.headers["Authorization"] == world.spec.authorization
    assert request.headers["User-Agent"] == "ai-dlc-platform"
    assert request.headers["X-Correlation-Id"] == CORRELATION
    assert request.url.userinfo == b""
    for request in world.requests:
        assert TOKEN not in str(request.url)
        assert base64.b64encode(TOKEN.encode()).decode() not in str(request.url)


def test_an_unusable_correlation_id_is_not_sent(name):
    world = World(name).route_read()
    context = world.spec.context(world.alias)
    object.__setattr__(context, "correlation_id", "bad\r\nX-Injected: 1")
    world.spec.read(world.provider, context)
    assert "X-Correlation-Id" not in world.requests[-1].headers
    assert "X-Injected" not in world.requests[-1].headers


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (403, "UPSTREAM_AUTH_CONFIGURATION"),
        (404, "RESOURCE_NOT_FOUND"),
        (409, None),
        (422, None),
        (429, "TRANSIENT_UPSTREAM_FAILURE"),
        (500, "TRANSIENT_UPSTREAM_FAILURE"),
        (503, "TRANSIENT_UPSTREAM_FAILURE"),
    ],
)
def test_status_codes_map_to_stable_failures(name, status, code, caplog):
    caplog.set_level(logging.DEBUG)
    world = World(name).route_read(reply(status, {"message": BODY_CANARY, "token": TOKEN}))
    with pytest.raises(world.spec.failure) as caught:
        world.read()
    assert caught.value.code is world.spec.codes[code or world.spec.rejected]
    assert len(world.requests) == 1
    assert_content_free(caught.value)
    assert TOKEN not in caplog.text and BODY_CANARY not in caplog.text


def test_github_rate_limit_reported_as_403_is_transient():
    world = World("github").route_read(
        reply(403, {"message": BODY_CANARY}, headers={"X-RateLimit-Remaining": "0"})
    )
    with pytest.raises(GitProviderFailure) as caught:
        world.read()
    assert caught.value.code is GitErrorCode.TRANSIENT_UPSTREAM_FAILURE


@pytest.mark.parametrize(
    ("responder", "code"),
    [
        (failing(httpx.ReadTimeout(BODY_CANARY)), "UPSTREAM_TIMEOUT"),
        (failing(httpx.ConnectTimeout(BODY_CANARY)), "UPSTREAM_TIMEOUT"),
        (failing(httpx.ConnectError(BODY_CANARY)), "TRANSIENT_UPSTREAM_FAILURE"),
        (reply(200, content=b"<html>" + BODY_CANARY.encode()), "MALFORMED_UPSTREAM_RESPONSE"),
        (reply(200, ["not", "an", "object"]), "MALFORMED_UPSTREAM_RESPONSE"),
        (reply(200, {"unexpected": BODY_CANARY}), "MALFORMED_UPSTREAM_RESPONSE"),
        (
            reply(200, content=b'{"pad":"' + b"x" * MAX_RESPONSE_BYTES + b'"}'),
            "MALFORMED_UPSTREAM_RESPONSE",
        ),
    ],
    ids=["read-timeout", "connect-timeout", "unreachable", "not-json", "array", "shape", "big"],
)
def test_transport_and_body_failures_map_to_stable_failures(name, responder, code):
    world = World(name).route_read(responder)
    with pytest.raises(world.spec.failure) as caught:
        world.read()
    assert caught.value.code is world.spec.codes[code]
    assert len(world.requests) == 1
    assert_content_free(caught.value)


def test_redirects_are_never_followed(name):
    world = World(name).route_read(
        reply(302, headers={"Location": "https://attacker.invalid/collect"})
    )
    with pytest.raises(world.spec.failure) as caught:
        world.read()
    assert caught.value.code is world.spec.codes.MALFORMED_UPSTREAM_RESPONSE
    assert [request.url.host for request in world.requests] == [
        httpx.URL(world.spec.settings["base_url"]).host
    ]


def test_rejected_credential_is_reread_once_when_the_secret_rotated(name):
    world = World(name)
    rotated_secret = {
        key: ROTATED if value == TOKEN else value for key, value in world.spec.secret.items()
    }
    expected = world.spec.authorization

    def upstream_accepts_only(header_holder):
        def make(request: httpx.Request) -> httpx.Response:
            if request.headers["Authorization"] != header_holder[0]:
                return httpx.Response(401, json={"message": BODY_CANARY})
            return httpx.Response(200, json=load(world.spec.read_route[2]))

        return make

    accepted = [expected]
    world.route_read(upstream_accepts_only(accepted))
    first = world.read()
    assert world.store.reads == [world.secret_name]

    # The provider now only accepts the rotated credential; the cached one is stale.
    world.store.rotate(world.secret_name, rotated_secret)
    accepted[0] = (
        f"Bearer {ROTATED}"
        if expected.startswith("Bearer")
        else _basic(next(iter(world.spec.secret.values())), ROTATED)
    )
    assert world.read() == first
    assert world.store.reads == [world.secret_name] * 2
    assert len(world.requests) == 3


def test_rejected_current_credential_fails_as_auth_configuration(name):
    world = World(name).route_read(reply(401, {"message": BODY_CANARY}))
    with pytest.raises(world.spec.failure) as caught:
        world.read()
    assert caught.value.code is world.spec.codes.UPSTREAM_AUTH_CONFIGURATION
    # One request, one re-read that finds the same version, and no second attempt.
    assert len(world.requests) == 1
    assert world.store.reads == [world.secret_name] * 2
    assert_content_free(caught.value)


@pytest.mark.parametrize(
    "scenario", ["read_only_write", "disabled", "unassigned", "other_provider", "missing"]
)
def test_refused_connections_make_no_http_request(name, scenario):
    options = {
        "read_only_write": {"access": AccessMode.READ_ONLY},
        "disabled": {"status": ConnectionStatus.DISABLED},
        "unassigned": {"initiatives": ("initiative-b",)},
        "other_provider": {"connection_provider": OTHER_PROVIDER[name]},
        "missing": {},
    }[scenario]
    world = World(name, **options)
    if scenario == "missing":
        world.connections.items.clear()
    operations = [world.write] if scenario == "read_only_write" else [world.read, world.write]
    for operation in operations:
        with pytest.raises(world.spec.failure) as caught:
            operation()
        assert caught.value.code is world.spec.codes.UPSTREAM_AUTH_CONFIGURATION
        assert_content_free(caught.value)
    assert world.requests == []


def test_read_only_connection_still_reads(name):
    world = World(name, access=AccessMode.READ_ONLY).route_read()
    assert world.read() is not None


def test_secret_without_the_providers_fields_makes_no_http_request(name):
    world = World(name, secret={"host": "db.example.com"})
    with pytest.raises(world.spec.failure) as caught:
        world.read()
    assert caught.value.code is world.spec.codes.UPSTREAM_AUTH_CONFIGURATION
    assert world.requests == []


# --- GitHub ---------------------------------------------------------------------------------

GH = "/repos/example-org/billing"


def test_github_reads_are_normalised():
    world = World("github")
    world.route_read()
    world.route("GET", f"{GH}/branches/feature/login", fixture("github/branch.json"))
    world.route(
        "GET",
        f"{GH}/branches",
        reply(
            200,
            load("github/branches.json"),
            headers={"Link": '<https://attacker.invalid/next?page=2>; rel="next"'},
        ),
        reply(200, load("github/branches.json")),
    )
    world.route("GET", f"{GH}/compare/main...feature/login", fixture("github/compare.json"))
    world.route("GET", f"{GH}/pulls/42", fixture("github/pull_request.json"))
    provider, context = world.provider, world.context

    assert world.read() == RepositoryInfo(
        repository_id=REPO, display_name="billing", default_branch="main"
    )
    assert provider.get_branch(
        context, GetBranchRequest(repository_id=REPO, branch="feature/login")
    ) == BranchInfo(repository_id=REPO, name="feature/login", head_sha=A, protected=True)

    page = provider.list_branches(context, ListBranchesRequest(repository_id=REPO, page_size=2))
    assert [item.name for item in page.branches] == ["feature/login", "main"]
    assert (page.has_more, page.next_cursor) == (True, "2")
    assert query_of(world.requests[-1]) == {"per_page": "2", "page": "1"}
    last = provider.list_branches(
        context, ListBranchesRequest(repository_id=REPO, page_size=2, cursor=page.next_cursor)
    )
    assert (last.has_more, last.next_cursor) == (False, None)
    assert query_of(world.requests[-1]) == {"per_page": "2", "page": "2"}
    assert world.requests[-1].url.host == "api.github.com"

    diff = provider.get_diff(
        context,
        GetRemoteDiffRequest(repository_id=REPO, base_ref="main", head_ref="feature/login"),
    )
    assert [(item.path, item.change, item.additions, item.deletions) for item in diff.files] == [
        ("src/login.py", "added", 12, 0),
        ("README.md", "modified", 1, 1),
        ("docs/old.md", "deleted", 0, 4),
        ("src/auth.py", "renamed", 0, 0),
    ]
    assert diff.files[0].patch.startswith("@@") and diff.files[2].patch is None
    assert (diff.changed_file_count, diff.omitted_file_count, diff.truncated) == (4, 0, False)

    assert provider.get_pull_request(
        context, GetPullRequestRequest(repository_id=REPO, number=42)
    ) == PullRequestInfo(
        repository_id=REPO,
        number=42,
        title="Add login flow",
        state="open",
        base_branch="main",
        head_branch="feature/login",
        author_display="example-dev",
    )
    for request in world.requests:
        assert request.headers["Accept"] == "application/vnd.github+json"
        assert request.headers["X-GitHub-Api-Version"] == "2022-11-28"


def test_github_merged_pull_request_and_bad_cursor():
    world = World("github").route(
        "GET", f"{GH}/pulls/42", fixture("github/pull_request.json", state="closed", merged=True)
    )
    result = world.provider.get_pull_request(
        world.context, GetPullRequestRequest(repository_id=REPO, number=42)
    )
    assert result.state == "merged"
    with pytest.raises(GitProviderFailure) as caught:
        world.provider.list_branches(
            world.context, ListBranchesRequest(repository_id=REPO, cursor="https://x.invalid")
        )
    assert caught.value.code is GitErrorCode.INVALID_ARGUMENT
    assert len(world.requests) == 1


def test_github_diff_is_cut_to_the_models_limits():
    files = [
        {
            "filename": f"src/file_{index}.py",
            "status": "modified",
            "additions": 1,
            "deletions": 1,
            "patch": "+" + "x" * (5000 if index == 0 else 1000),
        }
        for index in range(150)
    ]
    world = World("github").route(
        "GET", f"{GH}/compare/main...feature/login", reply(200, {"files": files})
    )
    diff = world.provider.get_diff(
        world.context,
        GetRemoteDiffRequest(repository_id=REPO, base_ref="main", head_ref="feature/login"),
    )
    assert (len(diff.files), diff.changed_file_count, diff.omitted_file_count) == (100, 150, 50)
    assert diff.files[0].patch is None and diff.files[1].patch is not None
    assert diff.patches_truncated and diff.truncated
    assert sum(len(item.patch or "") for item in diff.files) <= 32768


def test_github_rejects_a_hostile_path_in_a_diff():
    world = World("github").route(
        "GET",
        f"{GH}/compare/main...feature/login",
        reply(
            200,
            {
                "files": [
                    {
                        "filename": "../../etc/passwd",
                        "status": "added",
                        "additions": 1,
                        "deletions": 0,
                    }
                ]
            },
        ),
    )
    with pytest.raises(GitProviderFailure) as caught:
        world.provider.get_diff(
            world.context,
            GetRemoteDiffRequest(repository_id=REPO, base_ref="main", head_ref="feature/login"),
        )
    assert caught.value.code is GitErrorCode.MALFORMED_UPSTREAM_RESPONSE
    assert_content_free(caught.value, "passwd")


def test_github_create_branch_reads_the_source_then_creates_the_ref():
    world = World("github")
    world.route("GET", f"{GH}/git/ref/heads/main", fixture("github/ref.json"))
    world.route(
        "POST",
        f"{GH}/git/refs",
        reply(201, {"ref": "refs/heads/feature/new", "object": {"sha": B, "type": "commit"}}),
    )
    result = world.provider.create_branch(
        world.context,
        CreateBranchRequest(repository_id=REPO, branch="feature/new", source_branch="main"),
    )
    assert result == BranchInfo(repository_id=REPO, name="feature/new", head_sha=B)
    assert world.calls() == [("GET", f"{GH}/git/ref/heads/main"), ("POST", f"{GH}/git/refs")]
    assert sent(world.requests[-1]) == {"ref": "refs/heads/feature/new", "sha": B}

    world.route("POST", f"{GH}/git/refs", reply(422, {"message": "Reference already exists"}))
    with pytest.raises(GitProviderFailure) as caught:
        world.provider.create_branch(
            world.context,
            CreateBranchRequest(repository_id=REPO, branch="feature/new", source_branch="main"),
        )
    assert caught.value.code is GitErrorCode.INVALID_ARGUMENT


def test_github_update_branch_is_a_checked_fast_forward_only_ref_update():
    world = World("github")
    world.route("GET", f"{GH}/git/ref/heads/main", fixture("github/ref.json"))
    world.route(
        "PATCH",
        f"{GH}/git/refs/heads/main",
        reply(200, {"ref": "refs/heads/main", "object": {"sha": C, "type": "commit"}}),
    )
    request = UpdateBranchRequest(
        repository_id=REPO, branch="main", commit_sha=C, expected_head_sha=B
    )
    assert world.provider.update_branch(world.context, request) == BranchInfo(
        repository_id=REPO, name="main", head_sha=C
    )
    assert sent(world.requests[-1]) == {"sha": C, "force": False}

    # The remote head moved since approval: nothing is written.
    before = len(world.requests)
    stale = UpdateBranchRequest(
        repository_id=REPO, branch="main", commit_sha=C, expected_head_sha=A
    )
    with pytest.raises(GitProviderFailure) as caught:
        world.provider.update_branch(world.context, stale)
    assert caught.value.code is GitErrorCode.INVALID_ARGUMENT
    assert world.calls()[before:] == [("GET", f"{GH}/git/ref/heads/main")]

    # GitHub refuses a non-fast-forward with 422.
    world.route("PATCH", f"{GH}/git/refs/heads/main", reply(422, {"message": BODY_CANARY}))
    with pytest.raises(GitProviderFailure) as caught:
        world.provider.update_branch(world.context, request)
    assert caught.value.code is GitErrorCode.INVALID_ARGUMENT
    assert all(sent(item)["force"] is False for item in world.requests if item.method == "PATCH")


def test_github_pull_request_writes():
    world = World("github")
    world.route("POST", f"{GH}/pulls", fixture("github/pull_request.json", status=201))
    world.route("GET", f"{GH}/pulls/42", fixture("github/pull_request.json"))
    world.route("PATCH", f"{GH}/pulls/42", fixture("github/pull_request.json", title="Renamed"))
    created = world.write()
    assert (created.number, created.base_branch, created.head_branch) == (
        42,
        "main",
        "feature/login",
    )
    assert sent(world.requests[-1]) == {
        "title": "Add login flow",
        "head": "feature/login",
        "base": "main",
        "body": "",
    }

    updated = world.provider.update_pull_request(
        world.context,
        UpdatePullRequestRequest(
            repository_id=REPO, number=42, head_branch="feature/login", title="Renamed"
        ),
    )
    assert updated.title == "Renamed"
    assert world.calls()[-2:] == [("GET", f"{GH}/pulls/42"), ("PATCH", f"{GH}/pulls/42")]
    assert sent(world.requests[-1]) == {"title": "Renamed"}

    before = len(world.requests)
    with pytest.raises(GitProviderFailure) as caught:
        world.provider.update_pull_request(
            world.context,
            UpdatePullRequestRequest(
                repository_id=REPO, number=42, head_branch="feature/other", description="x"
            ),
        )
    assert caught.value.code is GitErrorCode.INVALID_ARGUMENT
    assert world.calls()[before:] == [("GET", f"{GH}/pulls/42")]


# --- GitLab ---------------------------------------------------------------------------------

GL = "/api/v4/projects/example-org%2Fbilling"


def test_gitlab_reads_are_normalised():
    world = World("gitlab")
    world.route_read()
    world.route("GET", f"{GL}/repository/branches/feature%2Flogin", fixture("gitlab/branch.json"))
    world.route(
        "GET",
        f"{GL}/repository/branches",
        reply(200, load("gitlab/branches.json"), headers={"X-Next-Page": "2"}),
        reply(200, load("gitlab/branches.json"), headers={"X-Next-Page": ""}),
    )
    world.route("GET", f"{GL}/repository/compare", fixture("gitlab/compare.json"))
    world.route("GET", f"{GL}/merge_requests/42", fixture("gitlab/merge_request.json"))
    provider, context = world.provider, world.context

    assert world.read() == RepositoryInfo(
        repository_id=REPO, display_name="Billing", default_branch="main"
    )
    assert provider.get_branch(
        context, GetBranchRequest(repository_id=REPO, branch="feature/login")
    ) == BranchInfo(repository_id=REPO, name="feature/login", head_sha=A, protected=True)

    page = provider.list_branches(context, ListBranchesRequest(repository_id=REPO, page_size=2))
    assert (len(page.branches), page.has_more, page.next_cursor) == (2, True, "2")
    last = provider.list_branches(
        context, ListBranchesRequest(repository_id=REPO, page_size=2, cursor="2")
    )
    assert (last.has_more, last.next_cursor) == (False, None)
    assert query_of(world.requests[-1]) == {"per_page": "2", "page": "2"}

    diff = provider.get_diff(
        context,
        GetRemoteDiffRequest(repository_id=REPO, base_ref="main", head_ref="feature/login"),
    )
    assert query_of(world.requests[-1]) == {
        "from": "main",
        "to": "feature/login",
        "straight": "false",
    }
    assert [(item.path, item.change, item.additions, item.deletions) for item in diff.files] == [
        ("src/login.py", "added", 2, 0),
        ("README.md", "modified", 1, 1),
        ("docs/old.md", "deleted", 0, 2),
        ("src/auth.py", "renamed", 0, 0),
    ]
    assert diff.files[3].patch is None and not diff.truncated

    assert provider.get_pull_request(
        context, GetPullRequestRequest(repository_id=REPO, number=42)
    ) == PullRequestInfo(
        repository_id=REPO,
        number=42,
        title="Add login flow",
        state="open",
        base_branch="main",
        head_branch="feature/login",
        author_display="Example Developer",
    )


def test_gitlab_incomplete_compare_is_reported_as_truncated():
    world = World("gitlab").route(
        "GET", f"{GL}/repository/compare", fixture("gitlab/compare.json", compare_timeout=True)
    )
    diff = world.provider.get_diff(
        world.context,
        GetRemoteDiffRequest(repository_id=REPO, base_ref="main", head_ref="feature/login"),
    )
    assert diff.patches_truncated and diff.truncated and diff.omitted_file_count == 0


def test_gitlab_writes():
    world = World("gitlab")
    world.route(
        "POST",
        f"{GL}/repository/branches",
        fixture("gitlab/branch.json", status=201, name="feature/new"),
    )
    world.route("POST", f"{GL}/merge_requests", fixture("gitlab/merge_request.json", status=201))
    world.route("GET", f"{GL}/merge_requests/42", fixture("gitlab/merge_request.json"))
    world.route(
        "PUT", f"{GL}/merge_requests/42", fixture("gitlab/merge_request.json", title="Renamed")
    )

    branch = world.provider.create_branch(
        world.context,
        CreateBranchRequest(repository_id=REPO, branch="feature/new", source_branch="main"),
    )
    assert (branch.name, branch.head_sha) == ("feature/new", A)
    assert sent(world.requests[-1]) == {"branch": "feature/new", "ref": "main"}

    assert world.write().state == "open"
    assert sent(world.requests[-1]) == {
        "source_branch": "feature/login",
        "target_branch": "main",
        "title": "Add login flow",
        "description": "",
    }

    updated = world.provider.update_pull_request(
        world.context,
        UpdatePullRequestRequest(
            repository_id=REPO, number=42, head_branch="feature/login", description="More."
        ),
    )
    assert updated.title == "Renamed"
    assert sent(world.requests[-1]) == {"description": "More."}

    before = len(world.requests)
    with pytest.raises(GitProviderFailure) as caught:
        world.provider.update_pull_request(
            world.context,
            UpdatePullRequestRequest(
                repository_id=REPO, number=42, head_branch="feature/other", title="x"
            ),
        )
    assert caught.value.code is GitErrorCode.INVALID_ARGUMENT
    assert world.calls()[before:] == [("GET", f"{GL}/merge_requests/42")]


@pytest.mark.parametrize(
    ("name", "branch_path", "branch_fixture"),
    [
        ("gitlab", f"{GL}/repository/branches/feature%2Flogin", "gitlab/branch.json"),
        (
            "bitbucket",
            "/2.0/repositories/example-org/billing/refs/branches/feature/login",
            "bitbucket/branch.json",
        ),
    ],
)
def test_providers_without_a_ref_update_api_confirm_but_never_move_a_branch(
    name, branch_path, branch_fixture
):
    world = World(name).route("GET", branch_path, fixture(branch_fixture))
    confirmed = world.provider.update_branch(
        world.context,
        UpdateBranchRequest(
            repository_id=REPO, branch="feature/login", commit_sha=A, expected_head_sha=B
        ),
    )
    assert confirmed.head_sha == A

    with pytest.raises(GitProviderFailure) as caught:
        world.provider.update_branch(
            world.context,
            UpdateBranchRequest(
                repository_id=REPO, branch="feature/login", commit_sha=C, expected_head_sha=A
            ),
        )
    assert caught.value.code is GitErrorCode.INVALID_ARGUMENT
    assert {method for method, _ in world.calls()} == {"GET"}

    # It is still a write: a read-only connection is refused before any request.
    read_only = World(name, access=AccessMode.READ_ONLY)
    with pytest.raises(GitProviderFailure):
        read_only.provider.update_branch(
            read_only.context,
            UpdateBranchRequest(
                repository_id=REPO, branch="feature/login", commit_sha=A, expected_head_sha=A
            ),
        )
    assert read_only.requests == []


# --- Bitbucket Cloud ------------------------------------------------------------------------

BB = "/2.0/repositories/example-org/billing"


def test_bitbucket_reads_are_normalised():
    world = World("bitbucket")
    world.route_read()
    world.route("GET", f"{BB}/refs/branches/feature/login", fixture("bitbucket/branch.json"))
    world.route("GET", f"{BB}/refs/branches/main", fixture("bitbucket/branch_main.json"))
    world.route(
        "GET",
        f"{BB}/refs/branches",
        fixture("bitbucket/branches.json"),
        fixture("bitbucket/branches.json", next=None),
    )
    world.route("GET", f"{BB}/diffstat/{A}..{B}", fixture("bitbucket/diffstat.json"))
    world.route("GET", f"{BB}/pullrequests/42", fixture("bitbucket/pull_request.json"))
    provider, context = world.provider, world.context

    assert world.read() == RepositoryInfo(
        repository_id=REPO, display_name="Billing", default_branch="main"
    )
    assert provider.get_branch(
        context, GetBranchRequest(repository_id=REPO, branch="feature/login")
    ) == BranchInfo(repository_id=REPO, name="feature/login", head_sha=A)

    page = provider.list_branches(context, ListBranchesRequest(repository_id=REPO, page_size=2))
    assert (len(page.branches), page.has_more, page.next_cursor) == (2, True, "2")
    last = provider.list_branches(
        context, ListBranchesRequest(repository_id=REPO, page_size=2, cursor=page.next_cursor)
    )
    assert (last.has_more, last.next_cursor) == (False, None)
    assert query_of(world.requests[-1]) == {"pagelen": "2", "page": "2", "sort": "name"}

    diff = provider.get_diff(
        context,
        GetRemoteDiffRequest(repository_id=REPO, base_ref="main", head_ref="feature/login"),
    )
    assert [(item.path, item.change, item.additions, item.deletions) for item in diff.files] == [
        ("src/login.py", "added", 12, 0),
        ("README.md", "modified", 1, 1),
        ("docs/old.md", "deleted", 0, 4),
        ("src/auth.py", "renamed", 0, 0),
    ]
    assert (diff.changed_file_count, diff.truncated) == (4, False)

    assert provider.get_pull_request(
        context, GetPullRequestRequest(repository_id=REPO, number=42)
    ) == PullRequestInfo(
        repository_id=REPO,
        number=42,
        title="Add login flow",
        state="open",
        base_branch="main",
        head_branch="feature/login",
        author_display="Example Developer",
    )
    # The ``next`` link in the branch page pointed elsewhere; it was never requested.
    assert {request.url.host for request in world.requests} == {"api.bitbucket.org"}


def test_bitbucket_large_diff_counts_files_it_omits():
    values = [
        {"status": "modified", "lines_added": 1, "lines_removed": 0, "new": {"path": f"f{i}.py"}}
        for i in range(100)
    ]
    world = World("bitbucket")
    world.route("GET", f"{BB}/refs/branches/feature/login", fixture("bitbucket/branch.json"))
    world.route("GET", f"{BB}/refs/branches/main", fixture("bitbucket/branch_main.json"))
    world.route(
        "GET",
        f"{BB}/diffstat/{A}..{B}",
        reply(200, {"values": values, "next": "https://attacker.invalid/p2"}),
        reply(200, {"values": values[:30]}),
    )
    diff = world.provider.get_diff(
        world.context,
        GetRemoteDiffRequest(repository_id=REPO, base_ref="main", head_ref="feature/login"),
    )
    assert (len(diff.files), diff.changed_file_count, diff.omitted_file_count) == (100, 130, 30)
    assert diff.truncated
    assert {request.url.host for request in world.requests} == {"api.bitbucket.org"}


def test_bitbucket_writes_and_basic_auth():
    world = World("bitbucket", secret={"username": "example-bot", "password": TOKEN})
    world.route("GET", f"{BB}/refs/branches/main", fixture("bitbucket/branch_main.json"))
    world.route(
        "POST", f"{BB}/refs/branches", fixture("bitbucket/branch.json", 201, name="feature/new")
    )
    world.route("POST", f"{BB}/pullrequests", fixture("bitbucket/pull_request.json", status=201))
    world.route("GET", f"{BB}/pullrequests/42", fixture("bitbucket/pull_request.json"))
    world.route(
        "PUT", f"{BB}/pullrequests/42", fixture("bitbucket/pull_request.json", title="Renamed")
    )

    branch = world.provider.create_branch(
        world.context,
        CreateBranchRequest(repository_id=REPO, branch="feature/new", source_branch="main"),
    )
    assert branch.name == "feature/new"
    assert sent(world.requests[-1]) == {"name": "feature/new", "target": {"hash": B}}
    assert world.requests[-1].headers["Authorization"] == _basic("example-bot", TOKEN)

    assert world.write().number == 42
    assert sent(world.requests[-1]) == {
        "title": "Add login flow",
        "description": "",
        "source": {"branch": {"name": "feature/login"}},
        "destination": {"branch": {"name": "main"}},
    }

    updated = world.provider.update_pull_request(
        world.context,
        UpdatePullRequestRequest(
            repository_id=REPO, number=42, head_branch="feature/login", description="More."
        ),
    )
    assert updated.title == "Renamed"
    # Bitbucket requires the title on every update, so the current one is sent back.
    assert sent(world.requests[-1]) == {"title": "Add login flow", "description": "More."}


def test_live_registry_selects_an_adapter_per_provider():
    world = World("github")
    registry = LiveGitProviderRegistry(world.runtime, world.client)
    assert isinstance(registry.get(GitProvider.GITHUB), GitHubProvider)
    assert isinstance(registry.get(GitProvider.GITLAB), GitLabProvider)
    assert isinstance(registry.get(GitProvider.BITBUCKET), BitbucketCloudProvider)
    assert registry.get("unknown") is None


# --- Jira Cloud -----------------------------------------------------------------------------

JI = "/rest/api/3"


def test_jira_issue_is_normalised_and_its_document_flattened():
    world = World("jira").route_read()
    issue = world.read()
    assert query_of(world.requests[-1])["fields"].split(",") == [
        "summary",
        "status",
        "issuetype",
        "priority",
        "assignee",
        "updated",
        "project",
        "description",
        "labels",
        "issuelinks",
    ]
    assert (issue.issue_key, issue.project_key, issue.issue_type) == ("EX-7", "EX", "Story")
    assert (issue.summary, issue.status, issue.priority) == (
        "Add login flow",
        "In Progress",
        "High",
    )
    assert issue.assignee_display == "Example Developer"
    assert issue.updated_at == datetime(2024, 5, 1, 10, 15, 30, tzinfo=UTC)
    assert issue.description == (
        "Goal\nUsers sign in with SSO\nOwner: @Example Developer\nKeep sessions short"
    )
    assert issue.labels == ("auth", "login")
    assert issue.linked_issue_keys == ("EX-9", "EX-3")


def test_jira_document_conversion_is_bounded_and_minimal():
    assert to_adf("one\n\ntwo") == {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "one"}]},
            {"type": "paragraph", "content": []},
            {"type": "paragraph", "content": [{"type": "text", "text": "two"}]},
        ],
    }
    assert from_adf(to_adf("one\n\ntwo")) == "one\n\ntwo"
    assert from_adf(None) is None
    nested: dict = {"type": "text", "text": "deep"}
    for _ in range(500):
        nested = {"type": "paragraph", "content": [nested]}
    assert from_adf(nested) == ""
    wide = {"type": "doc", "content": [{"type": "text", "text": "x" * 6000}] * 5}
    assert len(from_adf(wide)) == 10000


def test_jira_search_sends_quoted_jql_in_the_body_and_pages_by_token():
    world = World("jira").route("POST", f"{JI}/search/jql", fixture("jira/search.json"))
    page = world.provider.search_issues(
        world.context,
        SearchJiraIssuesRequest(
            project_key="EX",
            text='login "sso" OR project = OTHER',
            status="In Progress",
            labels=("auth",),
            page_size=2,
            cursor="page-token-1",
        ),
    )
    request = world.requests[-1]
    assert request.url.query == b""
    assert sent(request) == {
        "jql": (
            'project = "EX" AND text ~ "login \\"sso\\" OR project = OTHER"'
            ' AND status = "In Progress" AND labels = "auth" ORDER BY key ASC'
        ),
        "maxResults": 2,
        "fields": ["summary", "status", "issuetype", "priority", "assignee", "updated", "project"],
        "nextPageToken": "page-token-1",
    }
    assert [item.issue_key for item in page.issues] == ["EX-7", "EX-8"]
    assert (page.has_more, page.next_cursor) == (True, "page-token-2")

    world.route("POST", f"{JI}/search/jql", reply(200, {"issues": [], "isLast": True}))
    last = world.provider.search_issues(world.context, SearchJiraIssuesRequest(project_key="EX"))
    assert (last.issues, last.has_more, last.next_cursor) == ((), False, None)
    assert "nextPageToken" not in sent(world.requests[-1])


def test_jira_writes():
    world = World("jira")
    world.route("POST", f"{JI}/issue", fixture("jira/created.json", status=201))
    world.route("GET", f"{JI}/issue/EX-42", fixture("jira/issue_status.json", key="EX-42"))
    world.route(
        "GET",
        f"{JI}/issue/EX-7",
        fixture("jira/issue_status.json"),
    )
    world.route("PUT", f"{JI}/issue/EX-7", reply(204, content=b""))
    world.route("POST", f"{JI}/issue/EX-7/transitions", reply(204, content=b""))
    world.route("POST", f"{JI}/issue/EX-7/comment", fixture("jira/comment.json", status=201))
    provider, context = world.provider, world.context

    created = provider.create_issue(
        context,
        CreateJiraIssueRequest(
            project_key="EX", issue_type="Story", summary="Add logout", description="Line one"
        ),
    )
    assert (created.issue_key, created.project_key, created.status) == (
        "EX-42",
        "EX",
        "In Progress",
    )
    assert sent(world.requests[-2]) == {
        "fields": {
            "project": {"key": "EX"},
            "issuetype": {"name": "Story"},
            "summary": "Add logout",
            "description": to_adf("Line one"),
        }
    }
    # The created issue is read back by key on the configured site, not through ``self``.
    assert world.requests[-1].url.host == "example.atlassian.net"

    before = len(world.requests)
    updated = provider.update_issue(
        context, UpdateJiraIssueRequest(project_key="EX", issue_key="EX-7", summary="Renamed")
    )
    assert (updated.issue_key, updated.status) == ("EX-7", "In Progress")
    assert world.calls()[before:] == [("GET", f"{JI}/issue/EX-7"), ("PUT", f"{JI}/issue/EX-7")]
    assert sent(world.requests[-1]) == {"fields": {"summary": "Renamed"}}

    before = len(world.requests)
    world.route(
        "GET",
        f"{JI}/issue/EX-7",
        fixture("jira/issue_status.json"),
        reply(
            200, {"key": "EX-7", "fields": {"status": {"name": "Done"}, "project": {"key": "EX"}}}
        ),
    )
    moved = provider.transition_issue(
        context, TransitionJiraIssueRequest(project_key="EX", issue_key="EX-7", transition_id="31")
    )
    assert moved.status == "Done"
    assert world.calls()[before:] == [
        ("GET", f"{JI}/issue/EX-7"),
        ("POST", f"{JI}/issue/EX-7/transitions"),
        ("GET", f"{JI}/issue/EX-7"),
    ]
    assert sent(world.requests[-2]) == {"transition": {"id": "31"}}

    comment = world.write()
    assert (comment.comment_id, comment.issue_key) == ("20001", "EX-7")
    assert comment.created_at == datetime(2024, 5, 2, 8, 0, tzinfo=UTC)
    assert sent(world.requests[-1]) == {"body": to_adf("Deployed.")}


def test_jira_does_not_write_through_the_old_key_of_a_moved_issue():
    world = World("jira").route(
        "GET",
        f"{JI}/issue/EX-7",
        reply(
            200,
            {"key": "OTHER-3", "fields": {"status": {"name": "Open"}, "project": {"key": "OTHER"}}},
        ),
    )
    for operation in (
        world.write,
        lambda: world.provider.update_issue(
            world.context,
            UpdateJiraIssueRequest(project_key="EX", issue_key="EX-7", summary="x"),
        ),
        lambda: world.provider.transition_issue(
            world.context,
            TransitionJiraIssueRequest(project_key="EX", issue_key="EX-7", transition_id="31"),
        ),
    ):
        with pytest.raises(JiraProviderFailure) as caught:
            operation()
        assert caught.value.code is JiraErrorCode.RESOURCE_NOT_FOUND
    assert {method for method, _ in world.calls()} == {"GET"}


# --- ServiceNow -----------------------------------------------------------------------------

SN = "/api/now/table"


def incident(**fields):
    return GetServiceNowRecordRequest(
        scope_id="incident", record_type=RecordType.INCIDENT, **fields
    )


def test_servicenow_tables_are_a_fixed_allowlist():
    assert {table for table, _ in TABLES.values()} == {"incident", "sc_request"}
    assert set(TABLES) == set(RecordType)


def test_servicenow_record_is_normalised_from_stored_and_display_values():
    world = World("servicenow").route_read()
    record = world.read()
    params = query_of(world.requests[-1])
    assert params["sysparm_display_value"] == "all"
    assert params["sysparm_exclude_reference_link"] == "true"
    assert "caller_id" in params["sysparm_fields"].split(",")
    assert (record.record_id, record.number) == (SYS_ID, "INC0010001")
    assert (record.scope_id, record.record_type) == ("incident", RecordType.INCIDENT)
    assert (record.state, record.priority) == ("In Progress", "2 - High")
    assert (record.assignment_group, record.assignee_display) == ("Service Desk", "Example Agent")
    assert record.requester_display == "Example Caller"
    assert record.description == "Users cannot sign in since 09:00."
    # The stored value is UTC; the display value is in the integration user's time zone.
    assert record.updated_at == datetime(2024, 5, 1, 10, 15, 30, tzinfo=UTC)


def test_servicenow_request_records_use_their_own_table():
    world = World("servicenow").route(
        "GET", f"{SN}/sc_request/{SYS_ID}", fixture("servicenow/incident.json")
    )
    record = world.provider.get_record(
        world.context,
        GetServiceNowRecordRequest(
            scope_id="request", record_type=RecordType.REQUEST, record_id=SYS_ID
        ),
    )
    assert (record.scope_id, record.record_type) == ("request", RecordType.REQUEST)
    assert "requested_for" in query_of(world.requests[-1])["sysparm_fields"].split(",")


def test_servicenow_search_builds_an_encoded_query_and_pages_by_offset():
    world = World("servicenow").route("GET", f"{SN}/incident", fixture("servicenow/incidents.json"))
    page = world.provider.search_records(
        world.context,
        SearchServiceNowRecordsRequest(
            scope_id="incident",
            record_type=RecordType.INCIDENT,
            number="INC0010001",
            state="In Progress",
            text="login",
            assignment_group="Service Desk",
            page_size=2,
            cursor="4",
        ),
    )
    params = query_of(world.requests[-1])
    assert params["sysparm_query"] == (
        "number=INC0010001^state=In Progress^assignment_group.name=Service Desk"
        "^short_descriptionLIKElogin^ORdescriptionLIKElogin^ORDERBYsys_id"
    )
    assert (params["sysparm_limit"], params["sysparm_offset"]) == ("3", "4")
    assert [item.number for item in page.records] == ["INC0010001", "INC0010002"]
    assert (page.has_more, page.next_cursor) == (True, "6")
    assert {item.state for item in page.records} == {"In Progress"}

    # Filtering on the stored choice value returns that value, as the service requires.
    by_value = world.provider.search_records(
        world.context,
        SearchServiceNowRecordsRequest(
            scope_id="incident", record_type=RecordType.INCIDENT, state="2", page_size=5
        ),
    )
    assert {item.state for item in by_value.records} == {"2"}
    assert (by_value.has_more, by_value.next_cursor) == (False, None)


@pytest.mark.parametrize("field", ["text", "state", "assignment_group"])
def test_servicenow_filter_that_could_extend_the_query_is_never_sent(field):
    world = World("servicenow")
    page = world.provider.search_records(
        world.context,
        SearchServiceNowRecordsRequest(
            scope_id="incident",
            record_type=RecordType.INCIDENT,
            **{field: "x^ORassignment_group.name=Finance"},
        ),
    )
    assert (page.records, page.has_more) == ((), False)
    assert world.requests == []

    disabled = World("servicenow", status=ConnectionStatus.DISABLED)
    with pytest.raises(ServiceNowProviderFailure):
        disabled.provider.search_records(
            disabled.context,
            SearchServiceNowRecordsRequest(
                scope_id="incident", record_type=RecordType.INCIDENT, **{field: "a^b"}
            ),
        )


def test_servicenow_bad_cursor_is_refused_without_a_request():
    world = World("servicenow")
    with pytest.raises(ServiceNowProviderFailure) as caught:
        world.provider.search_records(
            world.context,
            SearchServiceNowRecordsRequest(
                scope_id="incident", record_type=RecordType.INCIDENT, cursor="-1"
            ),
        )
    assert caught.value.code is ServiceNowErrorCode.MALFORMED_UPSTREAM_RESPONSE
    assert world.requests == []


def test_servicenow_writes():
    world = World("servicenow")
    world.route("POST", f"{SN}/incident", fixture("servicenow/incident.json", status=201))
    world.route("PATCH", f"{SN}/incident/{SYS_ID}", fixture("servicenow/incident.json"))
    provider, context = world.provider, world.context

    created = world.write()
    assert (created.record_id, created.number, created.state) == (
        SYS_ID,
        "INC0010001",
        "In Progress",
    )
    assert sent(world.requests[-1]) == {"short_description": "Outage"}
    assert "sysparm_input_display_value" not in query_of(world.requests[-1])

    updated = provider.update_record(
        context,
        UpdateServiceNowRecordRequest(
            scope_id="incident",
            record_type=RecordType.INCIDENT,
            record_id=SYS_ID,
            state="In Progress",
            description="Root cause found.",
        ),
    )
    assert updated.record_id == SYS_ID
    assert sent(world.requests[-1]) == {
        "description": "Root cause found.",
        "state": "In Progress",
    }
    assert query_of(world.requests[-1])["sysparm_input_display_value"] == "true"

    for channel, field in (
        (JournalChannel.COMMENT, "comments"),
        (JournalChannel.WORK_NOTE, "work_notes"),
    ):
        entry = provider.add_comment(
            context,
            AddServiceNowCommentRequest(
                scope_id="incident",
                record_type=RecordType.INCIDENT,
                record_id=SYS_ID,
                channel=channel,
                body="Restarted the service.",
            ),
        )
        assert sent(world.requests[-1]) == {field: "Restarted the service."}
        assert (entry.record_id, entry.channel, entry.entry_id) == (SYS_ID, channel, f"{SYS_ID}.4")
        assert entry.created_at == datetime(2024, 5, 1, 10, 15, 30, tzinfo=UTC)


OAUTH_SECRET = {"client_id": "example-client", "client_secret": TOKEN}
ACCESS = "oauth-access-canary-1"


def test_servicenow_oauth_token_is_fetched_once_and_cached():
    world = World("servicenow", secret=OAUTH_SECRET).route_read()
    world.route("POST", "/oauth_token.do", fixture("servicenow/token.json"))
    world.read()
    world.read()
    assert world.calls() == [
        ("POST", "/oauth_token.do"),
        ("GET", f"{SN}/incident/{SYS_ID}"),
        ("GET", f"{SN}/incident/{SYS_ID}"),
    ]
    token_request = world.requests[0]
    assert "Authorization" not in token_request.headers
    assert token_request.url.query == b""
    assert {key: value[0] for key, value in parse_qs(token_request.content.decode()).items()} == {
        "grant_type": "client_credentials",
        "client_id": "example-client",
        "client_secret": TOKEN,
    }
    assert world.requests[1].headers["Authorization"] == f"Bearer {ACCESS}"
    assert "provider" in repr(world.provider).lower()
    assert ACCESS not in repr(world.provider) + repr(vars(world.provider))


def test_servicenow_expired_oauth_token_is_replaced_exactly_once():
    world = World("servicenow", secret=OAUTH_SECRET)
    tokens = iter([ACCESS, "oauth-access-canary-2", "oauth-access-canary-3"])
    world.route(
        "POST",
        "/oauth_token.do",
        lambda request: httpx.Response(
            200, json={"access_token": next(tokens), "expires_in": 1799}
        ),
    )
    world.route_read()
    world.read()
    world.route_read(
        lambda request: (
            httpx.Response(401, json={"message": BODY_CANARY})
            if request.headers["Authorization"] == f"Bearer {ACCESS}"
            else httpx.Response(200, json=load("servicenow/incident.json"))
        )
    )
    assert world.read().record_id == SYS_ID
    assert [method for method, _ in world.calls()] == ["POST", "GET", "GET", "POST", "GET"]

    # A fresh token that is refused as well is a real failure, not a loop.
    world.route_read(reply(401, {"message": BODY_CANARY}))
    before = len(world.requests)
    with pytest.raises(ServiceNowProviderFailure) as caught:
        world.read()
    assert caught.value.code is ServiceNowErrorCode.UPSTREAM_AUTH_CONFIGURATION
    assert [method for method, _ in world.calls()[before:]] == ["GET", "POST", "GET"]
    assert_content_free(caught.value, ACCESS)


@pytest.mark.parametrize("status", [400, 401])
def test_servicenow_refused_oauth_client_fails_as_auth_configuration(status):
    world = World("servicenow", secret=OAUTH_SECRET)
    world.route("POST", "/oauth_token.do", reply(status, {"error": "invalid_client"}))
    with pytest.raises(ServiceNowProviderFailure) as caught:
        world.read()
    assert caught.value.code is ServiceNowErrorCode.UPSTREAM_AUTH_CONFIGURATION
    assert world.calls() == [("POST", "/oauth_token.do")]


# --- probes ---------------------------------------------------------------------------------


class Upstream:
    """A scripted upstream for a probe, which is called without a runtime."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Callable] = {}
        self.fallback: Callable | None = None

    def client(self) -> httpx.Client:
        # Deliberately permissive: the HTTP boundary must refuse redirects on its own.
        return httpx.Client(transport=httpx.MockTransport(self.handle), follow_redirects=True)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        responder = self.routes.get((request.method, path_of(request)), self.fallback)
        if responder is None:
            raise AssertionError(f"unexpected request {request.method} {path_of(request)}")
        return responder(request)

    def route(self, path: str, responder, method: str = "GET") -> Upstream:
        self.routes[(method, path)] = responder
        return self

    def calls(self) -> list[str]:
        return [path_of(request) for request in self.requests]


PROBES = {
    "github": (GitHubProbe, "/orgs/example-org"),
    "gitlab": (GitLabProbe, "/api/v4/groups/example-org"),
    "bitbucket": (BitbucketProbe, "/2.0/repositories/example-org"),
    "jira": (JiraProbe, "/rest/api/3/myself"),
    "servicenow": (ServiceNowProbe, "/api/now/table/incident"),
}
VALIDATE_BODIES = {
    "github": "github/org.json",
    "gitlab": "gitlab/group.json",
    "bitbucket": "bitbucket/repositories.json",
    "jira": "jira/myself.json",
    "servicenow": "servicenow/probe_rows.json",
}


def endpoint(name: str) -> ConnectionEndpoint:
    return ConnectionEndpoint(
        f"{name}-main", name, dict(SPECS[name].settings), AccessMode.READ_WRITE
    )


def secret(name: str, fields: dict[str, str] | None = None) -> ConnectionSecret:
    return ConnectionSecret(fields or SPECS[name].secret, "v1")


def probe(name: str, upstream: Upstream):
    return PROBES[name][0](upstream.client)


def test_probe_validate_makes_one_cheap_authenticated_read(name):
    upstream = Upstream()
    upstream.fallback = fixture(VALIDATE_BODIES[name])
    assert probe(name, upstream).validate(endpoint(name), secret(name), timeout=5.0) is None
    first = upstream.requests[0]
    assert (first.method, path_of(first)) == ("GET", PROBES[name][1])
    assert f"https://{first.url.host}" == SPECS[name].settings["base_url"]
    for request in upstream.requests:
        assert request.headers["Authorization"] == SPECS[name].authorization
        assert request.headers["User-Agent"] == "ai-dlc-platform"
        assert TOKEN not in str(request.url)
    assert len(upstream.requests) <= 2


@pytest.mark.parametrize(
    ("responder", "code"),
    [
        (reply(403, {"message": BODY_CANARY}), "permission_denied"),
        (reply(429, {"message": BODY_CANARY}), "rate_limited"),
        (reply(500, {"message": BODY_CANARY}), "endpoint_unreachable"),
        (reply(302, headers={"Location": "https://attacker.invalid/"}), "unexpected_response"),
        (reply(200, content=b"<html>" + BODY_CANARY.encode()), "unexpected_response"),
        (failing(httpx.ReadTimeout(BODY_CANARY)), "endpoint_timeout"),
        (failing(httpx.ConnectError(BODY_CANARY)), "endpoint_unreachable"),
    ],
    ids=["403", "429", "500", "redirect", "not-json", "timeout", "unreachable"],
)
@pytest.mark.parametrize("operation", ["validate", "discover"])
def test_probe_failures_are_known_content_free_codes(name, operation, responder, code):
    upstream = Upstream()
    upstream.fallback = responder
    target = probe(name, upstream)
    with pytest.raises(ProbeFailure) as caught:
        if operation == "validate":
            target.validate(endpoint(name), secret(name), timeout=5.0)
        else:
            target.discover(endpoint(name), secret(name), query=None, limit=10, timeout=5.0)
    assert caught.value.code == code
    assert caught.value.code in ERROR_CODES
    assert_content_free(caught.value)
    assert {request.url.host for request in upstream.requests} == {
        httpx.URL(SPECS[name].settings["base_url"]).host
    }


def test_probe_reports_a_rejected_credential_so_the_secret_is_reread(name):
    upstream = Upstream()
    upstream.fallback = reply(401, {"message": BODY_CANARY})
    target = probe(name, upstream)
    with pytest.raises(CredentialRejected) as caught:
        target.validate(endpoint(name), secret(name), timeout=5.0)
    assert_content_free(caught.value)
    with pytest.raises(CredentialRejected):
        target.discover(endpoint(name), secret(name), query=None, limit=10, timeout=5.0)
    assert len(upstream.requests) == 2


def test_probe_not_found_owner_or_site(name):
    upstream = Upstream()
    upstream.fallback = reply(404, {"message": BODY_CANARY})
    if name == "gitlab":
        upstream.route("/api/v4/users", reply(200, []))
    with pytest.raises(ProbeFailure) as caught:
        probe(name, upstream).validate(endpoint(name), secret(name), timeout=5.0)
    assert caught.value.code == "endpoint_not_found"


def test_probe_with_a_secret_missing_its_fields_makes_no_request(name):
    upstream = Upstream()
    with pytest.raises(ProbeFailure) as caught:
        probe(name, upstream).validate(
            endpoint(name), secret(name, {"host": "db.example.com"}), timeout=5.0
        )
    assert caught.value.code == "secret_missing_fields"
    assert upstream.requests == []


def test_github_probe_falls_back_to_a_user_owner_and_discovers_repositories():
    upstream = Upstream()
    upstream.route("/orgs/example-org", reply(404, {}))
    upstream.route("/users/example-org", fixture("github/org.json"))
    upstream.route("/orgs/example-org/repos", reply(404, {}))
    upstream.route("/users/example-org/repos", reply(200, load("github/org_repos.json")))
    target = probe("github", upstream)
    target.validate(endpoint("github"), secret("github"), timeout=5.0)
    assert upstream.calls() == ["/orgs/example-org", "/users/example-org"]

    found = target.discover(
        endpoint("github"), secret("github"), query="BILLING", limit=10, timeout=5.0
    )
    assert [(item.id, item.name, dict(item.attributes), item.writable) for item in found] == [
        ("example-org/billing", "billing", {"owner": "example-org", "repository": "billing"}, True),
        (
            "example-org/billing-docs",
            "billing-docs",
            {"owner": "example-org", "repository": "billing-docs"},
            False,
        ),
    ]
    everything = target.discover(
        endpoint("github"), secret("github"), query=None, limit=1, timeout=5.0
    )
    assert [item.name for item in everything] == ["billing"]
    unknown = target.discover(
        endpoint("github"), secret("github"), query="web", limit=5, timeout=5.0
    )
    assert [item.writable for item in unknown] == [None]


def test_gitlab_probe_discovers_top_level_projects_with_write_access():
    upstream = Upstream()
    upstream.route("/api/v4/groups/example-org", fixture("gitlab/group.json"))
    upstream.route(
        "/api/v4/groups/example-org/projects", reply(200, load("gitlab/group_projects.json"))
    )
    target = probe("gitlab", upstream)
    target.validate(endpoint("gitlab"), secret("gitlab"), timeout=5.0)
    found = target.discover(
        endpoint("gitlab"), secret("gitlab"), query="bill", limit=20, timeout=5.0
    )
    assert query_of(upstream.requests[-1]) == {
        "per_page": "20",
        "order_by": "path",
        "search": "bill",
    }
    assert [(item.id, dict(item.attributes), item.writable) for item in found] == [
        ("example-org/billing", {"owner": "example-org", "repository": "billing"}, True),
        ("example-org/billing-docs", {"owner": "example-org", "repository": "billing-docs"}, False),
    ]

    user = Upstream()
    user.route("/api/v4/groups/example-org", reply(404, {}))
    user.route("/api/v4/users", reply(200, [{"id": 5, "username": "example-org"}]))
    probe("gitlab", user).validate(endpoint("gitlab"), secret("gitlab"), timeout=5.0)
    assert query_of(user.requests[-1]) == {"username": "example-org"}


def test_bitbucket_probe_discovers_workspace_repositories():
    upstream = Upstream()
    upstream.route("/2.0/repositories/example-org", fixture("bitbucket/repositories.json"))
    target = probe("bitbucket", upstream)
    found = target.discover(
        endpoint("bitbucket"), secret("bitbucket"), query='bill"ing', limit=500, timeout=5.0
    )
    assert query_of(upstream.requests[-1]) == {
        "pagelen": "100",
        "sort": "slug",
        "q": 'name ~ "bill\\"ing"',
    }
    assert [(item.id, dict(item.attributes), item.writable) for item in found] == [
        ("example-org/billing", {"owner": "example-org", "repository": "billing"}, None),
        ("example-org/billing-docs", {"owner": "example-org", "repository": "billing-docs"}, None),
    ]
    basic_secret = secret("bitbucket", {"username": "example-bot", "password": TOKEN})
    target.validate(endpoint("bitbucket"), basic_secret, timeout=5.0)
    assert upstream.requests[-1].headers["Authorization"] == _basic("example-bot", TOKEN)


def test_jira_probe_discovers_projects_and_which_accept_new_issues():
    upstream = Upstream()
    upstream.route(
        "/rest/api/3/project/search",
        lambda request: httpx.Response(
            200,
            json=load(
                "jira/projects_create.json"
                if request.url.params["action"] == "create"
                else "jira/projects.json"
            ),
        ),
    )
    found = probe("jira", upstream).discover(
        endpoint("jira"), secret("jira"), query="ex", limit=25, timeout=5.0
    )
    assert [query_of(request) for request in upstream.requests] == [
        {"maxResults": "25", "orderBy": "key", "query": "ex", "action": action}
        for action in ("create", "browse")
    ]
    assert [(item.id, item.name, item.writable) for item in found] == [
        ("EX", "Example", True),
        ("OPS", "Operations", False),
    ]


def test_servicenow_probe_reports_the_record_types_it_can_read():
    upstream = Upstream()
    upstream.route("/api/now/table/incident", fixture("servicenow/probe_rows.json"))
    upstream.route("/api/now/table/sc_request", reply(403, {"error": BODY_CANARY}))
    target = probe("servicenow", upstream)
    target.validate(endpoint("servicenow"), secret("servicenow"), timeout=5.0)
    assert query_of(upstream.requests[0]) == {"sysparm_limit": "1", "sysparm_fields": "sys_id"}
    found = target.discover(
        endpoint("servicenow"), secret("servicenow"), query=None, limit=10, timeout=5.0
    )
    assert [(item.id, item.name, dict(item.attributes)) for item in found] == [
        ("incident", "Incident", {"scope_id": "incident", "table": "incident"})
    ]
    assert (
        target.discover(
            endpoint("servicenow"), secret("servicenow"), query="request", limit=10, timeout=5.0
        )
        == ()
    )

    oauth = Upstream()
    oauth.fallback = fixture("servicenow/probe_rows.json")
    oauth.route("/oauth_token.do", fixture("servicenow/token.json"), method="POST")
    probe("servicenow", oauth).validate(
        endpoint("servicenow"), secret("servicenow", OAUTH_SECRET), timeout=5.0
    )
    assert oauth.requests[1].headers["Authorization"] == f"Bearer {ACCESS}"


def test_attach_live_probes_covers_the_five_http_providers():
    catalog = default_catalog()
    attach_live_probes(catalog, Upstream().client)
    for provider_id, (probe_type, _) in PROBES.items():
        assert isinstance(catalog.probe(provider_id), probe_type)
    assert catalog.probe("pgvector") is None
