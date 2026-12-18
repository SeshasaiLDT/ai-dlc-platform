"""The production workspace Git source, offline.

Real: the connection runtime, catalog and secret service, the credential helper script (run by
a real shell and by real Git), and one real ``git clone`` of a local bare repository. Doubles:
the secret store and, where the exact invocation is asserted, the process runner.
"""

import logging
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_dlc.adapters.connections.in_memory import InMemoryConnectionRepository
from ai_dlc.adapters.local_workspace import SafeProcessRunner, TemporaryWorkspaceManager
from ai_dlc.adapters.local_workspace import process as process_module
from ai_dlc.adapters.local_workspace.process import ProcessOutput
from ai_dlc.adapters.local_workspace.provider_source import (
    PUSH_DISABLED_URL,
    CredentialHelper,
    ProviderGitMaterializer,
    clone_url,
    git_options,
)
from ai_dlc.adapters.secrets import InMemorySecretStore
from ai_dlc.application.connections.catalog import default_catalog
from ai_dlc.application.connections.models import (
    AccessMode,
    Connection,
    ConnectionStatus,
    endpoint_fingerprint,
)
from ai_dlc.application.connections.ports import ConnectionEndpoint
from ai_dlc.application.connections.runtime import ConnectionRuntime
from ai_dlc.application.local_workspace.models import WorkspaceKey
from ai_dlc.application.local_workspace.ports import WorkspaceFailure
from ai_dlc.application.resource_bindings import GitRepositoryBinding
from ai_dlc.application.resource_bindings.models import ResourceType
from ai_dlc.application.secrets import ConnectionSecrets
from ai_dlc.domain.initiative.enums import GitProvider

GIT = Path(shutil.which("git") or "/usr/bin/git")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
INITIATIVE = "initiative-a"
TOKEN = "tok-SECRET-not-real-1"
ROTATED = "tok-SECRET-not-real-2"
API = {
    "github": "https://api.github.com",
    "gitlab": "https://gitlab.com",
    "bitbucket": "https://api.bitbucket.org",
}
GIT_HOST = {"github": "github.com", "gitlab": "gitlab.com", "bitbucket": "bitbucket.org"}


def endpoint(provider="github", base_url=None, owner="acme"):
    return ConnectionEndpoint(
        "source",
        provider,
        {"base_url": base_url or API[provider], "owner": owner},
        AccessMode.READ_ONLY,
    )


def binding(provider=GitProvider.GITHUB, owner="acme", repository="billing"):
    return GitRepositoryBinding(provider, "source", owner, repository)


class World:
    def __init__(
        self,
        tmp_path,
        *,
        provider="github",
        secret=None,
        status=ConnectionStatus.ENABLED,
        initiatives=(INITIATIVE,),
        base_url=None,
        hosts=None,
    ):
        settings = {"base_url": base_url or API[provider], "owner": "acme"}
        self.repository = InMemoryConnectionRepository()
        self.store = InMemorySecretStore()
        self.secrets = ConnectionSecrets(self.store, environment="runtime", ttl_seconds=0)
        self.name = self.secrets.reference(ResourceType.GIT_REPOSITORY, "source")
        self.hosts = hosts if hosts is not None else ["api.github.com", GIT_HOST[provider]]
        self.put(secret or {"token": TOKEN})
        self.repository.insert(
            Connection(
                connection_id="source",
                provider_id=provider,
                display_name="Source",
                settings=settings,
                secret_ref=self.name,
                initiatives=frozenset(initiatives),
                status=status,
                validated_endpoint=endpoint_fingerprint(provider, settings),
                revision=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        self.runtime = ConnectionRuntime(self.repository, self.secrets, default_catalog())
        self.helpers = tmp_path / "helpers"
        self.helpers.mkdir()
        self.container = tmp_path / "container"
        self.container.mkdir()
        self.home = self.container / "home"
        self.home.mkdir()
        self.destination = self.container / "repo"

    def put(self, document):
        self.store.rotate(self.name, {**document, "allowed_hosts": self.hosts})

    def materializer(self, runner, cls=ProviderGitMaterializer, **options):
        # DNS is never real in these tests: by default every host answers one public address.
        options.setdefault("resolve", public_dns)
        return cls(self.runtime, runner, helper_root=self.helpers, **options)

    def run(self, runner, bound=None, *, initiative=INITIATIVE, branch="main", **options):
        self.materializer(runner, **options).materialize(
            bound or binding(), self.destination, self.home, branch, 30, initiative_id=initiative
        )


PUBLIC = "140.82.112.4"


def public_dns(host, port):
    return [PUBLIC]


class FakeGit:
    """Records each invocation and asks the credential helper what real Git would be given."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes) or ["ok"]
        self.calls = []
        self.answers = []
        self.helpers = []

    version = "git version 2.39.5\n"

    def run(self, argv, *, cwd, home, timeout_seconds, stdin=None, output_limit=8192):
        if argv == ("git", "--version"):
            self.versions = getattr(self, "versions", 0) + 1
            return ProcessOutput(0, self.version, "", False, False, 1)
        self.calls.append(SimpleNamespace(argv=argv, cwd=cwd, home=home, timeout=timeout_seconds))
        setting = next(a for a in argv if a.startswith("credential.") and ".helper=!" in a)
        command = setting.split("=!", 1)[1]
        self.helpers.append(Path(command.strip("'")))
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        self.answers.append(
            subprocess.run(
                f"{command} get", shell=True, capture_output=True, text=True, check=True, env={}
            ).stdout
        )
        if outcome == "rejected":
            subprocess.run(f"{command} erase", shell=True, check=True, env={})
            return ProcessOutput(128, "", "fatal: Authentication failed for 'x'", False, False, 1)
        if outcome == "missing":
            return ProcessOutput(128, "", "fatal: repository 'x' not found", False, False, 1)
        if outcome == "failed":
            return ProcessOutput(128, "", f"fatal: unable to access {TOKEN}", False, False, 1)
        destination = Path(argv[-1])
        (destination / ".git").mkdir(parents=True)
        (destination / ".git" / "config").write_text("[core]\n")
        return ProcessOutput(0, "", "", False, False, 1)


def files_under(path: Path) -> list[Path]:
    return [item for item in path.rglob("*")]


# --- URL derivation ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "base_url", "expected"),
    [
        ("github", "https://api.github.com", "https://github.com/acme/billing.git"),
        ("github", "https://ghe.example.com/api/v3", "https://ghe.example.com/acme/billing.git"),
        ("github", "https://api.acme.ghe.com", "https://acme.ghe.com/acme/billing.git"),
        ("gitlab", "https://gitlab.com", "https://gitlab.com/acme/billing.git"),
        (
            "gitlab",
            "https://code.example.com/gitlab",
            "https://code.example.com/gitlab/acme/billing.git",
        ),
        ("bitbucket", "https://api.bitbucket.org", "https://bitbucket.org/acme/billing.git"),
    ],
)
def test_clone_url_is_derived_per_provider(provider, base_url, expected):
    assert clone_url(endpoint(provider, base_url), binding(GitProvider(provider))) == expected


@pytest.mark.parametrize(
    ("provider", "base_url"),
    [
        ("github", "https://ghe.example.com"),
        ("github", "https://ghe.example.com/api/v4"),
        ("github", "https://evil.github.com/api/v3"),
        ("github", "http://api.github.com"),
        ("github", "https://user:pw@api.github.com"),
        ("github", "https://api.github.com?x=1"),
        ("github", "https://127.0.0.1/api/v3"),
        ("github", "https://ghe.example.com:8443/api/v3"),
        ("bitbucket", "https://bitbucket.example.com"),
        ("gitlab", "ssh://gitlab.com"),
        ("gitlab", "https://gitlab.com/a b"),
        ("jira", "https://example.atlassian.net"),
    ],
)
def test_clone_url_refuses_an_unexpected_endpoint(provider, base_url):
    bound = binding(GitProvider(provider) if provider != "jira" else GitProvider.GITHUB)
    with pytest.raises(WorkspaceFailure) as error:
        clone_url(endpoint(provider, base_url), bound)
    assert error.value.code == "RUNTIME_CONFIGURATION"


@pytest.mark.parametrize(
    "hostile",
    [
        "..",
        "a/../b",
        "a/b",
        "-upload-pack=x",
        "a b",
        "a\nb",
        "a%2fb",
        "a@evil.example",
        "a:b",
        "a?b",
        "a#b",
        "a\\b",
        "x.git",
        "x.",
        "a..b",
        "",
        "a" * 101,
        None,
    ],
)
@pytest.mark.parametrize("field", ["owner", "repository"])
def test_clone_url_refuses_hostile_owner_and_repository(hostile, field):
    names = {"owner": "acme", "repository": "billing", field: hostile}
    bound = SimpleNamespace(provider=GitProvider.GITHUB, connection_alias="source", **names)
    with pytest.raises(WorkspaceFailure) as error:
        clone_url(endpoint(owner=names["owner"] or "acme"), bound)
    assert error.value.code == "RUNTIME_CONFIGURATION"


def test_clone_url_refuses_an_owner_the_connection_is_not_scoped_to():
    with pytest.raises(WorkspaceFailure):
        clone_url(endpoint(owner="acme"), binding(owner="other"))


def test_provider_mismatch_is_refused_before_any_process(tmp_path):
    world, git = World(tmp_path, provider="gitlab"), FakeGit()
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git, binding(GitProvider.GITHUB))
    assert error.value.code == "RUNTIME_CONFIGURATION"
    assert git.calls == [] and files_under(world.helpers) == []


# --- invocation -------------------------------------------------------------------------


def test_clone_invocation_is_exact_and_carries_no_credential(tmp_path, caplog):
    world, git = World(tmp_path), FakeGit()
    with caplog.at_level(logging.DEBUG):
        world.run(git)
    (call,) = git.calls
    helper = git.helpers[0]
    assert call.argv == (
        "git",
        # Git is told where the host is, so it does no lookup of its own.
        "-c",
        f"http.curloptResolve=github.com:443:{PUBLIC}",
        "-c",
        "credential.helper=",
        "-c",
        f"credential.https://github.com.helper=!{helper}",
        "-c",
        "core.askPass=",
        "-c",
        "credential.interactive=false",
        "-c",
        "http.followRedirects=false",
        "-c",
        "protocol.allow=never",
        "-c",
        "protocol.https.allow=always",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "submodule.recurse=false",
        "clone",
        "--quiet",
        "--depth",
        "1",
        "--single-branch",
        "--no-tags",
        "--no-recurse-submodules",
        "--template=",
        "--origin",
        "origin",
        "--config",
        f"remote.origin.pushurl={PUSH_DISABLED_URL}",
        "--branch",
        "main",
        "--",
        "https://github.com/acme/billing.git",
        str(world.destination),
    )
    assert call.cwd == world.container and call.home == world.home
    assert 0 < call.timeout <= 30
    assert all(TOKEN not in argument for argument in call.argv)
    # Git was offered the credential by the helper, which lived outside the workspace...
    assert git.answers == [f"username=x-access-token\npassword={TOKEN}\n"]
    assert helper.parent.parent == world.helpers.resolve()
    assert not helper.is_relative_to(world.container)
    # ...and is gone, with nothing left behind in the workspace container or the logs.
    assert files_under(world.helpers) == []
    for item in files_under(world.container):
        assert item.is_dir() or TOKEN not in item.read_text()
    assert TOKEN not in caplog.text


@pytest.mark.parametrize(
    ("provider", "secret", "scope", "answer"),
    [
        ("gitlab", {"token": TOKEN}, "https://gitlab.com", f"username=oauth2\npassword={TOKEN}\n"),
        (
            "bitbucket",
            {"token": TOKEN},
            "https://bitbucket.org",
            f"username=x-token-auth\npassword={TOKEN}\n",
        ),
        (
            "bitbucket",
            {"username": "svc", "password": TOKEN},
            "https://bitbucket.org",
            f"username=svc\npassword={TOKEN}\n",
        ),
    ],
)
def test_basic_username_convention_per_provider(tmp_path, provider, secret, scope, answer):
    world = World(
        tmp_path,
        provider=provider,
        secret=secret,
        hosts=["gitlab.com", "api.bitbucket.org", "bitbucket.org"],
    )
    git = FakeGit()
    world.run(git, binding(GitProvider(provider)))
    assert git.answers == [answer]
    assert any(a.startswith(f"credential.{scope}.helper=!") for a in git.calls[0].argv)
    assert git.calls[0].argv[-2] == f"{scope}/acme/billing.git"


def test_credential_with_a_line_break_is_refused(tmp_path):
    world, git = World(tmp_path, secret={"token": "a\nb"}), FakeGit()
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == "RUNTIME_CONFIGURATION" and git.calls == []


def test_credential_is_not_sent_to_a_git_host_the_secret_does_not_name(tmp_path):
    # The secret names the API host only; github.com is where the clone would send it.
    world, git = World(tmp_path, hosts=["api.github.com"]), FakeGit()
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == "RUNTIME_CONFIGURATION"
    assert git.calls == [] and files_under(world.helpers) == []


def test_custom_url_builder_cannot_leave_https_or_embed_a_credential(tmp_path):
    for url in (
        "http://github.com/acme/billing.git",
        "ssh://github.com/acme/billing.git",
        "file:///srv/repo.git",
        "https://user:pw@github.com/acme/billing.git",
        "https://github.com/acme/billing.git?x=1",
        "https://other.example.com/acme/billing.git",
    ):
        world, git = World(tmp_path), FakeGit()
        with pytest.raises(WorkspaceFailure) as error:
            world.run(git, url_builder=lambda endpoint, bound, url=url: url)
        assert error.value.code == "RUNTIME_CONFIGURATION" and git.calls == []
        shutil.rmtree(world.helpers)
        shutil.rmtree(world.container)


# --- refusals before any process --------------------------------------------------------


@pytest.mark.parametrize(
    "options",
    [
        {"status": ConnectionStatus.DISABLED},
        {"initiatives": ("initiative-b",)},
        {"initiatives": ()},
    ],
)
def test_disabled_or_unassigned_connection_clones_nothing(tmp_path, options):
    world, git = World(tmp_path, **options), FakeGit()
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == "RUNTIME_CONFIGURATION"
    assert str(error.value) == "RUNTIME_CONFIGURATION"
    assert git.calls == [] and world.store.reads == []
    assert files_under(world.helpers) == [] and not world.destination.exists()


def test_missing_initiative_or_secret_or_unknown_connection_clones_nothing(tmp_path):
    world, git = World(tmp_path), FakeGit()
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git, initiative=None)
    assert error.value.code == "RUNTIME_CONFIGURATION"
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git, GitRepositoryBinding(GitProvider.GITHUB, "absent", "acme", "billing"))
    assert error.value.code == "RUNTIME_CONFIGURATION"
    world.store.denied.add(world.name)
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == "RUNTIME_CONFIGURATION"
    assert git.calls == []


def test_unsafe_branch_is_refused_before_any_process(tmp_path):
    world, git = World(tmp_path), FakeGit()
    for branch in ("--upload-pack=x", "a..b", "a b", "main/", ""):
        with pytest.raises(WorkspaceFailure) as error:
            world.run(git, branch=branch)
        assert error.value.code == "RESOURCE_NOT_FOUND"
    assert git.calls == [] and world.store.reads == []


def test_helper_root_inside_the_workspace_container_is_refused(tmp_path):
    world, git = World(tmp_path), FakeGit()
    inside = world.container / "helpers"
    inside.mkdir()
    source = ProviderGitMaterializer(world.runtime, git, helper_root=inside)
    with pytest.raises(WorkspaceFailure) as error:
        source.materialize(
            binding(), world.destination, world.home, "main", 30, initiative_id=INITIATIVE
        )
    assert error.value.code == "RUNTIME_CONFIGURATION" and git.calls == []


# --- failures and rotation --------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "code"), [("missing", "RESOURCE_NOT_FOUND"), ("failed", "EXECUTION_FAILED")]
)
def test_failures_are_content_free_and_remove_the_helper(tmp_path, caplog, outcome, code):
    world, git = World(tmp_path), FakeGit(outcome)
    with caplog.at_level(logging.DEBUG), pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == code and str(error.value) == code
    assert error.value.__cause__ is None and error.value.__context__ is None
    assert len(git.calls) == 1
    assert files_under(world.helpers) == []
    assert TOKEN not in caplog.text and TOKEN not in repr(error.value)


def test_helper_is_removed_when_the_runner_raises(tmp_path):
    world = World(tmp_path)

    class Timeout(FakeGit):
        def run(self, argv, **options):
            if argv == ("git", "--version"):
                return super().run(argv, **options)
            self.calls.append(argv)
            assert len(files_under(world.helpers)) == 3  # directory, secret, script
            raise WorkspaceFailure("EXECUTION_TIMEOUT")

    git = Timeout()
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == "EXECUTION_TIMEOUT"
    assert len(git.calls) == 1 and files_under(world.helpers) == []


def test_rejected_credential_is_retried_once_with_the_rotated_secret(tmp_path):
    world = World(tmp_path)

    class Rotating(FakeGit):
        def run(self, argv, **options):
            result = super().run(argv, **options)
            if len(self.calls) == 1:
                # A refused attempt may leave a partial directory; rotation happens meanwhile.
                (world.destination / "partial").mkdir(parents=True)
                world.put({"token": ROTATED})
            return result

    git = Rotating("rejected", "ok")
    world.run(git)
    assert len(git.calls) == 2
    assert git.answers == [
        f"username=x-access-token\npassword={TOKEN}\n",
        f"username=x-access-token\npassword={ROTATED}\n",
    ]
    assert git.helpers[0] != git.helpers[1]
    assert not (world.destination / "partial").exists()
    assert files_under(world.helpers) == []


def test_rejected_current_credential_is_not_retried(tmp_path):
    world, git = World(tmp_path), FakeGit("rejected")
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == "RUNTIME_CONFIGURATION"
    assert error.value.__cause__ is None and error.value.__suppress_context__
    assert TOKEN not in repr(error.value.__context__)
    assert len(git.calls) == 1 and files_under(world.helpers) == []


def test_rotated_credential_rejected_again_stops_after_one_retry(tmp_path):
    world = World(tmp_path)

    class Rotating(FakeGit):
        def run(self, argv, **options):
            result = super().run(argv, **options)
            world.put({"token": ROTATED})
            return result

    git = Rotating("rejected")
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == "RUNTIME_CONFIGURATION"
    assert len(git.calls) == 2 and files_under(world.helpers) == []


# --- the helper, driven by real Git -----------------------------------------------------


def git_credential_fill(tmp_path, helper, host):
    runner = SafeProcessRunner({"git": GIT})
    home = tmp_path / "fill-home"
    home.mkdir(exist_ok=True)
    return runner.run(
        (
            "git",
            *git_options("https://github.com/acme/billing.git", helper.command),
            "credential",
            "fill",
        ),
        cwd=home,
        home=home,
        timeout_seconds=20,
        stdin=f"protocol=https\nhost={host}\n\n".encode(),
    )


def test_real_git_gets_the_credential_from_the_helper_for_the_clone_host_only(tmp_path):
    root = tmp_path / "helper root with space"
    root.mkdir()
    helper = CredentialHelper(root, "x-access-token", "p@ss'w\"ord $HOME `id` %s \\n")
    try:
        assert oct(helper.directory.stat().st_mode & 0o777) == "0o700"
        assert oct((helper.directory / "secret").stat().st_mode & 0o777) == "0o600"
        assert "p@ss" not in helper.path.read_text() and "p@ss" not in helper.command
        filled = git_credential_fill(tmp_path, helper, "github.com")
        assert filled.exit_code == 0
        assert "username=x-access-token\n" in filled.stdout
        assert "password=p@ss'w\"ord $HOME `id` %s \\n\n" in filled.stdout
        other = git_credential_fill(tmp_path, helper, "evil.example.com")
        assert other.exit_code != 0 and "p@ss" not in other.stdout + other.stderr
        assert not helper.rejected
    finally:
        helper.remove()
    assert files_under(root) == []


# --- a real clone -----------------------------------------------------------------------


def git(*args, cwd):
    return subprocess.run(
        [str(GIT), "-c", "protocol.file.allow=always", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        env={"HOME": str(cwd), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
    )


@pytest.fixture
def bare(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    identity = ("-c", "user.name=T", "-c", "user.email=t@example.com")
    git("init", "-b", "main", cwd=seed)
    for number in (1, 2):
        (seed / "file.txt").write_text(f"{number}\n")
        git("add", ".", cwd=seed)
        git(*identity, "commit", "-m", f"c{number}", cwd=seed)
    git("branch", "other", cwd=seed)
    git(*identity, "tag", "v1", cwd=seed)
    origin = tmp_path / "origin.git"
    assert git("clone", "--bare", str(seed), str(origin), cwd=tmp_path).returncode == 0
    return origin


class LocalFileSource(ProviderGitMaterializer):
    _protocol = "file"


def test_real_clone_leaves_a_shallow_single_branch_pushless_credential_free_repository(
    tmp_path, bare, monkeypatch, caplog
):
    world = World(tmp_path)
    spawned = []
    real_popen = subprocess.Popen

    def recording_popen(command, **options):
        spawned.append((list(command), dict(options["env"])))
        return real_popen(command, **options)

    monkeypatch.setattr(process_module.subprocess, "Popen", recording_popen)
    runner = SafeProcessRunner({"git": GIT})
    with caplog.at_level(logging.DEBUG):
        world.materializer(
            runner, LocalFileSource, url_builder=lambda endpoint, bound: bare.as_uri()
        ).materialize(
            binding(), world.destination, world.home, "main", 30, initiative_id=INITIATIVE
        )
    monkeypatch.undo()

    (command, environment) = spawned[0]
    assert len(spawned) == 1
    assert all(TOKEN not in part for part in command)
    assert all(TOKEN not in value for value in environment.values())
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
    assert environment["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert not {"GIT_ASKPASS", "SSH_ASKPASS", "GIT_CONFIG_COUNT"} & set(environment)

    repo = world.destination
    assert (repo / "file.txt").read_text() == "2\n"
    config = (repo / ".git" / "config").read_text()
    assert TOKEN not in config and "helper" not in config and "x-access-token" not in config
    assert git("remote", "get-url", "origin", cwd=repo).stdout.strip() == bare.as_uri()
    assert git("remote", "get-url", "--push", "origin", cwd=repo).stdout.strip() == (
        PUSH_DISABLED_URL
    )
    assert git("rev-parse", "--is-shallow-repository", cwd=repo).stdout.strip() == "true"
    assert git("rev-list", "--count", "HEAD", cwd=repo).stdout.strip() == "1"
    refs = git("for-each-ref", "--format=%(refname)", cwd=repo).stdout.split()
    assert sorted(set(refs) - {"refs/remotes/origin/HEAD"}) == [
        "refs/heads/main",
        "refs/remotes/origin/main",
    ]
    assert git("tag", cwd=repo).stdout.strip() == ""
    assert "+refs/heads/main:refs/remotes/origin/main" in config
    hooks = repo / ".git" / "hooks"
    assert not hooks.exists() or list(hooks.iterdir()) == []
    pushed = git("push", "origin", "main", cwd=repo)
    assert pushed.returncode != 0
    assert git("rev-parse", "refs/heads/main", cwd=bare).stdout.strip() != ""

    assert files_under(world.helpers) == []
    for item in files_under(world.container):
        if item.is_file():
            assert TOKEN.encode() not in item.read_bytes()
    assert TOKEN not in caplog.text


def test_real_clone_of_a_missing_branch_fails_without_content(tmp_path, bare):
    world = World(tmp_path)
    runner = SafeProcessRunner({"git": GIT})
    with pytest.raises(WorkspaceFailure) as error:
        world.materializer(
            runner, LocalFileSource, url_builder=lambda endpoint, bound: bare.as_uri()
        ).materialize(
            binding(), world.destination, world.home, "absent", 30, initiative_id=INITIATIVE
        )
    assert error.value.code == "RESOURCE_NOT_FOUND"
    assert str(tmp_path) not in str(error.value)
    assert files_under(world.helpers) == [] and not world.destination.exists()


# --- the manager passes the initiative --------------------------------------------------


def test_manager_forwards_the_workspace_initiative_and_cleans_up_on_refusal(tmp_path, bare):
    world = World(tmp_path)
    base = tmp_path / "workspaces"
    base.mkdir()
    source = world.materializer(
        SafeProcessRunner({"git": GIT}),
        LocalFileSource,
        url_builder=lambda endpoint, bound: bare.as_uri(),
    )
    manager = TemporaryWorkspaceManager(base, source)
    record = manager.prepare(
        WorkspaceKey(INITIATIVE, "workspace", "task", "repository"), "user", binding(), "main", 30
    )
    assert (record.root / "file.txt").is_file()
    assert files_under(world.helpers) == []
    # Another initiative is not offered this connection: nothing is cloned or left behind.
    with pytest.raises(WorkspaceFailure) as error:
        manager.prepare(
            WorkspaceKey("initiative-b", "workspace", "task", "repository"),
            "user",
            binding(),
            "main",
            30,
        )
    assert error.value.code == "RUNTIME_CONFIGURATION"
    assert [item.name for item in base.iterdir()] == [record.root.parent.name]


# --- the clone connects only to addresses the platform validated -------------------------

import http.server  # noqa: E402
import threading  # noqa: E402

from ai_dlc.adapters.local_workspace.provider_source import (  # noqa: E402
    MINIMUM_GIT,
    pinned_addresses,
)

SELF_HOSTED = "https://git.corp.example/api/v3"


def pin_of(call):
    values = [a for a in call.argv if a.startswith("http.curloptResolve=")]
    assert len(values) == 1
    pin = values[0].split("=", 1)[1]
    # libcurl: a "+" prefix makes the entry expire; the pin must be permanent for the clone.
    assert not pin.startswith("+") and not pin.startswith("-")
    return pin


@pytest.mark.parametrize("provider", ["github", "gitlab", "bitbucket"])
def test_a_public_repository_is_cloned_from_the_validated_address(tmp_path, provider):
    world = World(
        tmp_path,
        provider=provider,
        hosts=["api.github.com", "gitlab.com", "api.bitbucket.org", "github.com", "bitbucket.org"],
    )
    git, asked = FakeGit(), []

    def dns(host, port):
        asked.append((host, port))
        return [PUBLIC]

    world.run(git, binding(GitProvider(provider)), resolve=dns)
    assert asked == [(GIT_HOST[provider], 443)]  # resolved once, here
    (call,) = git.calls
    assert pin_of(call) == f"{GIT_HOST[provider]}:443:{PUBLIC}"
    # Credential, redirect and protocol restrictions are unchanged.
    for setting in ("http.followRedirects=false", "protocol.allow=never", "core.askPass="):
        assert setting in call.argv
    assert f"https://{GIT_HOST[provider]}/acme/billing.git" in call.argv


def test_an_approved_self_hosted_endpoint_is_cloned_from_its_validated_addresses(tmp_path):
    world = World(
        tmp_path,
        base_url=SELF_HOSTED,
        hosts=["git.corp.example"],
    )
    world.runtime._catalog._allowed_hosts = ("git.corp.example",)
    git, asked = FakeGit(), []

    def dns(host, port):
        asked.append(host)
        return ["203.0.113.9", "2606:4700::1111"]  # documentation range aside, both global

    # 203.0.113.0/24 is documentation space (not global); use real public ranges.
    def dns(host, port):  # noqa: F811
        asked.append(host)
        return ["104.18.32.7", "2606:4700::6812:2007"]

    world.run(
        git, resolve=dns, url_builder=lambda e, b: "https://git.corp.example/acme/billing.git"
    )
    assert asked == ["git.corp.example"]
    assert pin_of(git.calls[0]) == "git.corp.example:443:104.18.32.7,[2606:4700::6812:2007]"


@pytest.mark.parametrize(
    "answer",
    [
        ["10.0.0.5"],
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["192.168.1.10"],
        ["100.64.0.1"],
        ["::1"],
        ["fd00::1"],
        ["::ffff:10.0.0.1"],
        [],
        # Mixed: one public and one internal address. Refused whole, never "the public one".
        [PUBLIC, "10.0.0.5"],
        ["10.0.0.5", PUBLIC],
        [PUBLIC, "169.254.169.254"],
        [PUBLIC, "::1"],
    ],
)
def test_a_host_that_resolves_to_a_private_address_is_never_cloned(tmp_path, answer):
    world, git = World(tmp_path), FakeGit()
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git, resolve=lambda host, port: answer)
    assert error.value.code == "RUNTIME_CONFIGURATION"
    assert git.calls == [] and getattr(git, "versions", 0) == 0
    assert files_under(world.helpers) == [] and not world.destination.exists()
    assert TOKEN not in str(error.value)


def test_an_unresolvable_host_is_a_content_free_configuration_failure(tmp_path):
    world, git = World(tmp_path), FakeGit()

    def broken(host, port):
        raise OSError("Name or service not known: github.com")

    with pytest.raises(WorkspaceFailure) as error:
        world.run(git, resolve=broken)
    assert error.value.code == "RUNTIME_CONFIGURATION" and str(error.value) == (
        "RUNTIME_CONFIGURATION"
    )
    assert "github.com" not in repr(error.value) and error.value.__cause__ is None
    assert git.calls == []


def test_dns_rebinding_cannot_change_where_git_connects(tmp_path):
    """The name answers a public address to the platform's check and an internal one to any
    later lookup. Git is given the first and never looks the name up."""
    world, git = World(tmp_path), FakeGit()
    answers = [[PUBLIC], ["169.254.169.254"], ["10.0.0.5"]]
    lookups = []

    def rebinding(host, port):
        lookups.append(host)
        return answers.pop(0)

    world.run(git, resolve=rebinding)
    assert lookups == ["github.com"]  # one lookup in total, before Git starts
    assert pin_of(git.calls[0]) == f"github.com:443:{PUBLIC}"
    assert "169.254.169.254" not in " ".join(git.calls[0].argv)
    # The next clone is a new decision under the new answer: refused.
    (tmp_path / "second").mkdir()
    world2 = World(tmp_path / "second")
    git2 = FakeGit()
    with pytest.raises(WorkspaceFailure):
        world2.run(git2, resolve=rebinding)
    assert git2.calls == []


def test_a_rotated_credential_retry_is_pinned_again_to_a_fresh_validation(tmp_path):
    world = World(tmp_path)

    class Rotating(FakeGit):
        def run(self, argv, **options):
            if argv != ("git", "--version") and len(self.calls) == 0:
                world.put({"token": ROTATED})
            return super().run(argv, **options)

    git = Rotating("rejected", "ok")
    addresses = iter([[PUBLIC], ["104.18.32.7"]])
    world.run(git, resolve=lambda host, port: next(addresses))
    assert [pin_of(call) for call in git.calls] == [
        f"github.com:443:{PUBLIC}",
        "github.com:443:104.18.32.7",
    ]


@pytest.mark.parametrize(
    "version", ["git version 2.36.9\n", "git version 1.9.1\n", "garbage\n", ""]
)
def test_a_git_that_would_ignore_the_pin_is_refused(tmp_path, version):
    world, git = World(tmp_path), FakeGit()
    git.version = version
    with pytest.raises(WorkspaceFailure) as error:
        world.run(git)
    assert error.value.code == "RUNTIME_CONFIGURATION" and git.calls == []


@pytest.mark.parametrize(
    "version",
    [
        "git version 2.37.0\n",
        "git version 2.39.5\n",
        "git version 2.47.2 (Apple Git-1)\n",
        "git version 3.0.1\n",
    ],
)
def test_a_git_with_the_option_is_accepted_and_checked_once(tmp_path, version):
    world, git = World(tmp_path), FakeGit()
    git.version = version
    materializer = world.materializer(git)
    for index in range(2):
        destination = world.container / f"repo{index}"
        materializer.materialize(
            binding(), destination, world.home, "main", 30, initiative_id=INITIATIVE
        )
    assert len(git.calls) == 2 and git.versions == 1


def test_the_agent_images_git_floor_is_the_one_the_code_requires():
    text = (
        Path(__file__).resolve().parents[1] / "infrastructure/images/agent.Dockerfile"
    ).read_text()
    assert MINIMUM_GIT == (2, 37)
    assert (
        "2.37" in text
        and "sort -V" in text
        and "apt-get install -y --no-install-recommends git" in text
    )


def test_pinned_addresses_format():
    assert pinned_addresses("a.example.com", ["1.2.3.4"]) == "a.example.com:443:1.2.3.4"
    assert pinned_addresses("a.example.com", ["1.2.3.4", "2606:4700::1"]) == (
        "a.example.com:443:1.2.3.4,[2606:4700::1]"
    )


def test_the_installed_git_accepts_the_version_check_and_the_option(tmp_path):
    runner = SafeProcessRunner({"git": GIT})
    home = tmp_path / "home"
    home.mkdir()
    world = World(tmp_path)
    materializer = world.materializer(runner)
    materializer._require_pinning_git(tmp_path, home)  # the real Git, via the real runner
    assert materializer._git_checked is True


class Recorder(http.server.BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_GET(self):  # noqa: N802
        Recorder.seen.append(self.headers.get("Host", ""))
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


def test_real_git_connects_to_the_pinned_address_and_does_no_lookup_of_its_own(tmp_path):
    """The mechanism itself, with the Git that is installed: a name that cannot resolve is
    reached only because Git was told its address, and the request still names the host."""
    server = http.server.HTTPServer(("127.0.0.1", 0), Recorder)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    Recorder.seen = []
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    url = f"http://pinned.invalid:{port}/acme/billing.git"

    def ls(*options):
        return subprocess.run(
            [str(GIT), *options, "ls-remote", url],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

    try:
        unpinned = ls()
        assert unpinned.returncode != 0 and Recorder.seen == []  # .invalid never resolves
        pinned = ls("-c", f"http.curloptResolve=pinned.invalid:{port}:127.0.0.1")
        assert pinned.returncode != 0  # the server answers 404, but it was reached
        assert Recorder.seen and set(Recorder.seen) == {f"pinned.invalid:{port}"}
    finally:
        server.shutdown()
        server.server_close()


def test_the_pin_is_a_permanent_libcurl_entry_never_an_expiring_one():
    for addresses in (["1.2.3.4"], ["1.2.3.4", "2606:4700::1"]):
        pin = pinned_addresses("a.example.com", addresses)
        assert pin.startswith("a.example.com:443:")
        assert "+" not in pin and not pin.startswith("-")
    assert "``+``" in pinned_addresses.__doc__ and "permanent" in pinned_addresses.__doc__


@pytest.mark.parametrize("provider", ["github", "gitlab", "bitbucket"])
def test_no_clone_invocation_carries_an_expiring_resolve_entry(tmp_path, provider):
    world = World(
        tmp_path,
        provider=provider,
        hosts=["api.github.com", "gitlab.com", "api.bitbucket.org", "github.com", "bitbucket.org"],
    )
    git = FakeGit()
    world.run(git, binding(GitProvider(provider)))
    assert [a for a in git.calls[0].argv if "curloptResolve" in a] == [
        f"http.curloptResolve={GIT_HOST[provider]}:443:{PUBLIC}"
    ]
    assert not any(a.startswith("http.curloptResolve=+") for a in git.calls[0].argv)
