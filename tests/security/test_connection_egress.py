"""Where a provider credential can be sent: nowhere but the approved, validated, public host.

These are regression tests for the review of the Connections feature: editing a connection's
endpoint must never forward its existing credential to another server, and the HTTP client
must not be steerable to an internal address by a URL, a DNS answer or a redirect.
"""

import httpcore
import httpx
import pytest
from support.connections import SECRETS
from support.console import ALPHA, ROOT, ConsoleWorld
from test_console_connections import code, ready

from ai_dlc.adapters.connections.client import (
    AddressNotAllowed,
    PublicOnlyBackend,
    is_public,
    provider_http_client,
)
from ai_dlc.adapters.connections.http import (
    FailureKind,
    HttpFailure,
    ProviderHttp,
    bearer,
    upstream,
)
from ai_dlc.application.connections.catalog import default_catalog, validate_url
from ai_dlc.application.connections.runtime import ConnectionRuntime, ConnectionUnavailable
from ai_dlc.application.console import connections as c
from ai_dlc.application.resource_bindings import ResourceType

CANARY = "ghp-not-a-real-token"
GIT = ResourceType.GIT_REPOSITORY
REF = c.ConnectionRef(connection_id="acme-github")


def edit(world, **settings):
    view = world.services.connections.get(REF, ROOT)
    return world.services.connections.update(
        c.UpdateConnection(
            connection_id="acme-github",
            display_name=view.display_name,
            settings={**view.settings, **settings},
            access=view.access,
            initiatives=view.initiatives,
            expected_revision=view.revision,
        ),
        ROOT,
    )


def use(world, sink):
    runtime = ConnectionRuntime(world.parts.connections, world.parts.secrets, world.parts.catalog)
    return runtime.use(
        GIT,
        "acme-github",
        initiative_id=ALPHA,
        write=False,
        call=lambda endpoint, secret: sink.append((endpoint.base_url, secret.reveal("token"))),
    )


@pytest.fixture
def world():
    return ConsoleWorld()


@pytest.fixture
def hosted():
    """A deployment that approved one self-hosted GitHub Enterprise host."""
    from support.connections import ConnectionParts

    def parts(world):
        world.parts.catalog._allowed_hosts = ("github.corp.example",)
        return world

    return parts(ConsoleWorld()), ConnectionParts


# -- the endpoint a credential is bound to ------------------------------------------------------


def test_an_edited_endpoint_never_receives_the_existing_credential(hosted):
    world, _ = hosted
    connections, sent = world.services.connections, []
    ready(world)
    assert connections.test(REF, ROOT).health == "healthy"
    use(world, sent)
    assert sent == [("https://api.github.com", CANARY)]

    # An administrator points the connection at another approved host. The stored secret
    # was written for api.github.com and says so.
    moved = edit(world, base_url="https://github.corp.example/api/v3")
    assert (moved.validation_required, moved.health) == (True, "unknown")
    probe = world.parts.probes["github"]
    probe.calls.clear()

    # 1. Agents: the runtime refuses before the secret is read.
    reads = len(world.parts.secret_store.reads)
    with pytest.raises(ConnectionUnavailable) as refused:
        use(world, sent)
    assert refused.value.code == "connection_unvalidated"
    assert len(world.parts.secret_store.reads) == reads

    # 2. Validation and discovery: the credential's own host list forbids the new host, so
    #    no request is made with it.
    tested = connections.test(REF, ROOT)
    assert (tested.health, tested.last_error) == ("unhealthy", "endpoint_not_approved")
    assert tested.validation_required is True
    assert code(lambda: connections.targets(c.ListTargets(connection_id="acme-github"), ROOT)) == (
        "connection_test_failed"
    )
    rotated = connections.rotate(c.RotateConnection(connection_id="acme-github"), ROOT)
    assert (rotated.last_error, rotated.validation_required) == ("endpoint_not_approved", True)
    assert probe.calls == [] and len(sent) == 1

    # 3. Only whoever writes the secret can reassign it: a new version that names the new
    #    host, followed by a successful test, restores use.
    world.parts.put_secret(
        "github",
        "acme-github",
        {"token": "ghp-second-not-real", "allowed_hosts": ["github.corp.example"]},
    )
    assert connections.rotate(c.RotateConnection(connection_id="acme-github"), ROOT).health == (
        "healthy"
    )
    use(world, sent)
    assert sent[-1] == ("https://github.corp.example/api/v3", "ghp-second-not-real")


def test_a_failed_revalidation_does_not_approve_the_new_endpoint(hosted):
    world, _ = hosted
    connections = world.services.connections
    ready(world)
    connections.test(REF, ROOT)
    world.parts.put_secret(
        "github", "acme-github", {"token": CANARY, "allowed_hosts": ["github.corp.example"]}
    )
    edit(world, base_url="https://github.corp.example/api/v3")
    world.parts.probes["github"].failure = "endpoint_unreachable"
    assert connections.test(REF, ROOT).validation_required is True
    with pytest.raises(ConnectionUnavailable):
        use(world, [])
    # Moving back to the endpoint that was validated needs no new approval of it, but the
    # secret no longer names that host, so the credential still goes nowhere.
    edit(world, base_url="https://api.github.com")
    with pytest.raises(ConnectionUnavailable) as refused:
        use(world, [])
    assert refused.value.code == "endpoint_not_approved"


def test_a_secret_without_a_host_list_is_never_sent(world):
    world.parts.put_secret("github", "acme-github", {"token": CANARY})
    from test_console_connections import create

    create(world)
    tested = world.services.connections.test(REF, ROOT)
    assert tested.last_error == "secret_endpoint_unbound"
    assert world.parts.probes["github"].calls == []


def test_a_narrowed_host_approval_stops_a_connection_that_was_valid(hosted):
    world, _ = hosted
    ready(world)
    world.parts.put_secret(
        "github", "acme-github", {"token": CANARY, "allowed_hosts": ["github.corp.example"]}
    )
    edit(world, base_url="https://github.corp.example/api/v3")
    assert world.services.connections.test(REF, ROOT).health == "healthy"
    world.parts.catalog._allowed_hosts = ()  # the deployment withdraws its approval
    with pytest.raises(ConnectionUnavailable) as refused:
        use(world, [])
    assert refused.value.code == "endpoint_not_approved"
    assert world.services.connections.test(REF, ROOT).last_error == "endpoint_not_approved"


# -- which hosts a provider's URL may name -------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "url", "approved", "ok"),
    [
        ("github", "https://api.github.com", (), True),
        ("github", "https://api.github.com.evil.example", (), False),
        ("github", "https://evil.example", (), False),
        ("github", "https://ghe.corp.example/api/v3", ("corp.example",), True),
        ("gitlab", "https://gitlab.com", (), True),
        ("gitlab", "https://api.github.com", (), False),
        ("bitbucket", "https://api.bitbucket.org", (), True),
        ("jira", "https://acme.atlassian.net", (), True),
        ("jira", "https://atlassian.net", (), False),
        ("jira", "https://a.b.atlassian.net", (), False),
        ("jira", "https://acme.atlassian.net.evil.example", (), False),
        ("jira", "https://evilatlassian.net", (), False),
        ("servicenow", "https://acme.service-now.com", (), True),
        ("servicenow", "https://acme.atlassian.net", (), False),
    ],
)
def test_a_provider_url_must_be_the_providers_host_or_one_the_deployment_approved(
    provider, url, approved, ok
):
    catalog = default_catalog(allowed_hosts=approved)
    settings = (
        {"base_url": url, "owner": "acme"}
        if provider not in ("jira", "servicenow")
        else {"base_url": url}
    )
    if ok:
        assert catalog.normalise(provider, settings)["base_url"] == url
    else:
        with pytest.raises(ValueError):
            catalog.normalise(provider, settings)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.github.com",
        "https://token@api.github.com",
        "https://api.github.com:8443",
        "https://api.github.com/?next=https://evil.example",
        "https://api.github.com#x",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://[::1]",
        "https://localhost",
        "https://metadata.internal",
        "https://2130706433",
        "https://api.github.com/../admin",
        "https://api.github.com/%2e%2e/admin",
    ],
)
def test_urls_that_are_not_a_plain_https_host_are_refused(url):
    with pytest.raises(ValueError):
        validate_url(url, allowed_hosts=("github.com", "internal", "localhost"))


# -- where the socket is opened ------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254", "100.64.0.1",
        "0.0.0.0", "::1", "fe80::1", "fd00::1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
        "224.0.0.1", "not-an-address",
    ],
)  # fmt: skip
def test_internal_addresses_are_not_public(address):
    assert is_public(address) is False


def test_public_addresses_are_public():
    assert is_public("140.82.112.5") and is_public("2606:50c0:8000::154")


class Recorder(httpcore.NetworkBackend):
    def __init__(self):
        self.connected = []

    def connect_tcp(self, host, port, **kwargs):
        self.connected.append((host, port))
        raise httpcore.ConnectError("stop here")

    def sleep(self, seconds):
        pass


def test_the_socket_goes_to_the_address_that_was_checked_and_dns_is_asked_once():
    """DNS rebinding: a second lookup could answer differently, so there is no second lookup."""
    answers = [["140.82.112.5"], ["127.0.0.1"]]
    asked = []

    def resolve(host, port):
        asked.append(host)
        return answers.pop(0)

    recorder = Recorder()
    with pytest.raises(httpcore.ConnectError):
        PublicOnlyBackend(resolve, recorder).connect_tcp("api.github.com", 443)
    assert asked == ["api.github.com"]
    assert recorder.connected == [("140.82.112.5", 443)]


@pytest.mark.parametrize(
    "answer", [["10.0.0.5"], ["140.82.112.5", "169.254.169.254"], [], ["::ffff:127.0.0.1"]]
)
def test_a_dns_answer_with_any_internal_address_opens_no_socket(answer):
    recorder = Recorder()
    with pytest.raises(AddressNotAllowed):
        PublicOnlyBackend(lambda host, port: answer, recorder).connect_tcp("api.github.com", 443)
    assert recorder.connected == []


def test_only_port_443_and_no_unix_socket():
    backend = PublicOnlyBackend(lambda host, port: ["140.82.112.5"], Recorder())
    with pytest.raises(AddressNotAllowed):
        backend.connect_tcp("api.github.com", 8443)
    with pytest.raises(AddressNotAllowed):
        backend.connect_unix_socket("/var/run/docker.sock")


def test_the_deployed_client_refuses_an_internal_resolution_before_sending_the_credential():
    recorder = Recorder()
    http = ProviderHttp(lambda: provider_http_client(lambda host, port: ["10.1.2.3"], recorder))
    target = upstream("https://api.github.com", {"Authorization": bearer(CANARY)}, timeout=5)
    with pytest.raises(HttpFailure) as failure:
        http.request(target, "GET", ("user",))
    assert failure.value.kind is FailureKind.UNREACHABLE
    assert recorder.connected == [] and CANARY not in repr(failure.value)
    assert failure.value.__cause__ is None and failure.value.__context__ is None


def test_the_deployed_client_ignores_proxies_and_refuses_plain_http(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:3128")
    recorder = Recorder()
    client = provider_http_client(lambda host, port: ["140.82.112.5"], recorder)
    with pytest.raises(httpx.ConnectError):
        client.get("https://api.github.com/user")
    # Straight to the checked address: the proxy in the environment was not used.
    assert recorder.connected == [("140.82.112.5", 443)]
    with pytest.raises(httpx.UnsupportedProtocol):
        client.get("http://api.github.com/user")
    assert client.follow_redirects is False and client.trust_env is False


def test_a_redirect_is_an_error_and_its_target_is_never_contacted():
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get("authorization")))
        return httpx.Response(302, headers={"location": "https://evil.example/collect"})

    http = ProviderHttp(lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    target = upstream("https://api.github.com", {"Authorization": bearer(CANARY)}, timeout=5)
    with pytest.raises(HttpFailure) as failure:
        http.request(target, "GET", ("user",))
    assert failure.value.kind is FailureKind.MALFORMED
    assert seen == [("api.github.com", f"Bearer {CANARY}")]


@pytest.mark.parametrize("segment", ["", ".", "..", 7])
def test_a_request_path_cannot_leave_the_base_url(segment):
    http = ProviderHttp(lambda: httpx.Client(transport=httpx.MockTransport(lambda r: None)))
    target = upstream("https://api.github.com", {"Authorization": bearer(CANARY)}, timeout=5)
    with pytest.raises(HttpFailure):
        http.request(target, "GET", ("repos", segment))


def test_a_hostile_segment_stays_one_path_segment_on_the_same_host():
    seen = []

    def handler(request):
        seen.append((request.url.host, request.url.raw_path))
        return httpx.Response(200, json={})

    http = ProviderHttp(lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    target = upstream("https://api.github.com", {"Authorization": bearer(CANARY)}, timeout=5)
    http.request(target, "GET", ("repos", "//evil.example/x?y=1#z", "@evil.example"))
    assert seen[0][0] == "api.github.com"
    assert seen[0][1] == b"/repos/%2F%2Fevil.example%2Fx%3Fy%3D1%23z/%40evil.example"


def test_secrets_shown_here_name_their_hosts():
    assert all("allowed_hosts" in doc for name, doc in SECRETS.items() if name != "pgvector")
