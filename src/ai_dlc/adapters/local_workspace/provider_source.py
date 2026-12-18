"""Production workspace Git source: a read-only HTTPS clone through a managed connection.

Trust boundary. The clone URL is built here from the connection's validated settings and the
resolved binding's owner and repository; nothing an agent or user sent reaches it. The
credential is read through ``ConnectionRuntime`` (enabled, offered to the initiative, validated
endpoint, secret bound to its hosts) and is handed to Git only through a short-lived credential
helper that lives outside the workspace and is removed before ``materialize`` returns. It is
never placed in the URL, the argument list, the process environment, ``.git/config`` or any
message. Redirects are not followed, so the credential cannot travel to another host, and the
helper is configured for the clone host only.

The clone host is resolved here, once, under the policy every provider API call uses (all
addresses public, port 443), and Git is told to connect to exactly those addresses
(``http.curloptResolve``), so it never does a lookup of its own: a DNS answer that changes
between our check and Git's connection, or one that includes an internal address, cannot
redirect the credential. TLS still verifies the certificate against the host name.

After the clone the ``origin`` remote holds the plain URL and a disabled push URL. The
workspace keeps no way to authenticate: a later fetch or push from it has no credential.
"""

from __future__ import annotations

import os
import shlex
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from re import DOTALL, fullmatch
from time import monotonic
from urllib.parse import urlsplit

import httpcore

from ai_dlc.adapters.connections.client import (
    AddressNotAllowed,
    Resolver,
    _resolve,
    resolve_public,
)
from ai_dlc.application.connections.ports import ConnectionEndpoint
from ai_dlc.application.connections.runtime import ConnectionRuntime, ConnectionUnavailable
from ai_dlc.application.local_workspace.models import valid_branch
from ai_dlc.application.local_workspace.ports import WorkspaceFailure
from ai_dlc.application.resource_bindings import GitRepositoryBinding
from ai_dlc.application.resource_bindings.models import ResourceType
from ai_dlc.application.secrets import ConnectionSecret, CredentialRejected
from ai_dlc.domain.initiative.enums import GitProvider

from .process import SafeProcessRunner

#: Written as ``remote.origin.pushurl``. No transport exists for it, so a push cannot start.
PUSH_DISABLED_URL = "no-push://disabled"

_PROVIDERS = {
    "github": GitProvider.GITHUB,
    "gitlab": GitProvider.GITLAB,
    "bitbucket": GitProvider.BITBUCKET,
}
_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"
_BRANCH = r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}"
_HOST = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+"

UrlBuilder = Callable[[ConnectionEndpoint, GitRepositoryBinding], str]


def _misconfigured() -> WorkspaceFailure:
    return WorkspaceFailure("RUNTIME_CONFIGURATION")


def _segment(value: object) -> str:
    if (
        not isinstance(value, str)
        or fullmatch(_SEGMENT, value) is None
        or ".." in value
        or value.endswith((".", ".git"))
    ):
        raise _misconfigured()
    return value


def _api_base(value: object) -> str:
    """The stored API address, accepted only in the plain shape the catalog stores.

    Which hosts are approved is decided by the connection runtime (catalog and the secret's
    own host list) before this runs; this only refuses anything that is not a bare HTTPS
    address, so a clone URL is never built from a surprising value.
    """
    if not isinstance(value, str) or len(value) > 300:
        raise _misconfigured()
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError:
        raise _misconfigured() from None
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/")
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or "?" in value
        or "#" in value
        or port not in (None, 443)
        or fullmatch(_HOST, host) is None
        or fullmatch(r"[0-9.]+", host) is not None
        or fullmatch(r"(/[A-Za-z0-9._~-]+)*", path) is None
        or ".." in path
    ):
        raise _misconfigured()
    return f"https://{host}{path}"


def _web_base(provider: GitProvider, api_base: str) -> str:
    """The HTTPS address Git is served from, given the provider's validated API address."""
    host = urlsplit(api_base).hostname or ""
    path = urlsplit(api_base).path
    if provider is GitProvider.GITHUB:
        if api_base == "https://api.github.com":
            return "https://github.com"
        # GitHub Enterprise Server: https://<host>/api/v3.
        if path == "/api/v3" and not host.endswith("github.com"):
            return f"https://{host}"
        # GitHub Enterprise Cloud with data residency: https://api.<tenant>.ghe.com.
        if path == "" and host.startswith("api.") and host.endswith(".ghe.com"):
            return f"https://{host.removeprefix('api.')}"
        raise _misconfigured()
    if provider is GitProvider.GITLAB:
        return api_base
    if provider is GitProvider.BITBUCKET and api_base == "https://api.bitbucket.org":
        return "https://bitbucket.org"
    raise _misconfigured()


def clone_url(endpoint: ConnectionEndpoint, binding: GitRepositoryBinding) -> str:
    """``https://<web host>/<owner>/<repository>.git``, or ``RUNTIME_CONFIGURATION``.

    Refuses a connection of another provider than the binding's, a base URL that is not this
    provider's API shape, an owner other than the one the connection is scoped to, and any
    owner or repository that is not a single plain path segment.
    """
    provider = _PROVIDERS.get(endpoint.provider_id)
    if provider is None or provider is not binding.provider:
        raise _misconfigured()
    owner, repository = _segment(binding.owner), _segment(binding.repository)
    scoped = endpoint.settings.get("owner")
    if scoped is not None and scoped.lower() != owner.lower():
        raise _misconfigured()
    api_base = _api_base(endpoint.settings.get("base_url"))
    return f"{_web_base(provider, api_base)}/{owner}/{repository}.git"


def basic_credential(provider: GitProvider, secret: ConnectionSecret) -> tuple[str, str]:
    """The HTTP Basic pair each provider's Git endpoint expects for the stored credential."""
    if provider is GitProvider.BITBUCKET and not secret.has("token"):
        pair = (secret.reveal("username"), secret.reveal("password"))
    else:
        user = {
            GitProvider.GITHUB: "x-access-token",
            GitProvider.GITLAB: "oauth2",
            GitProvider.BITBUCKET: "x-token-auth",
        }[provider]
        pair = (user, secret.reveal("token"))
    if any(not part or any(ord(char) < 32 or ord(char) == 127 for char in part) for part in pair):
        # The helper protocol is line based; such a value could not be passed intact.
        raise _misconfigured()
    return pair


class CredentialHelper:
    """A private directory holding the credential and the script Git asks for it.

    The script uses shell builtins only. ``get`` prints the pair; ``erase`` (Git's signal that
    the remote refused it) leaves a marker. ``remove`` deletes everything and must be called.
    """

    def __init__(self, root: Path, username: str, password: str) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="aidlc-git-credential-", dir=root))
        self.path = self.directory / "helper"
        self._secret = self.directory / "secret"
        self._rejected = self.directory / "rejected"
        try:
            self._write(self._secret, f"{username}\n{password}\n", 0o600)
            script = (
                "#!/bin/sh\n"
                'case "$1" in\n'
                f"get) {{ IFS= read -r u && IFS= read -r p; }} < {shlex.quote(str(self._secret))}"
                " || exit 0\n"
                '  printf \'username=%s\\npassword=%s\\n\' "$u" "$p" ;;\n'
                f"erase) : > {shlex.quote(str(self._rejected))} ;;\n"
                "esac\n"
            )
            self._write(self.path, script, 0o700)
        except BaseException:
            self.remove()
            raise

    @staticmethod
    def _write(path: Path, text: str, mode: int) -> None:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)

    @property
    def command(self) -> str:
        """The ``credential.helper`` value: a path, never the credential."""
        return "!" + shlex.quote(str(self.path))

    @property
    def rejected(self) -> bool:
        return self._rejected.exists()

    def remove(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)
        if self.directory.exists():
            raise WorkspaceFailure("EXECUTION_FAILED")


#: ``http.curloptResolve`` (libcurl's CURLOPT_RESOLVE, per host) arrived in Git 2.37.
MINIMUM_GIT = (2, 37)


def pinned_addresses(host: str, addresses: list[str]) -> str:
    """``http.curloptResolve`` value: libcurl is told the addresses of ``host`` and never asks
    DNS. The entry has no ``+`` prefix: libcurl's CURLOPT_RESOLVE makes a ``+`` entry expire
    with the DNS cache's timeout, while an unprefixed entry is permanent for the life of the
    cache, so it cannot lapse mid-clone and fall back to a lookup. IPv6 addresses are
    bracketed. TLS is still negotiated for, and the certificate verified against, ``host``."""
    formatted = ",".join(f"[{item}]" if ":" in item else item for item in addresses)
    return f"{host}:443:{formatted}"


def git_options(
    url: str,
    helper_command: str,
    protocol: str = "https",
    pin: str | None = None,
) -> tuple[str, ...]:
    """Per-invocation configuration; none of it is written to the cloned repository."""
    parts = urlsplit(url)
    scope = f"{parts.scheme}://{parts.netloc}"
    return (
        *(("-c", f"http.curloptResolve={pin}") if pin else ()),
        # Drop any inherited helper, then answer for the clone host only.
        "-c",
        "credential.helper=",
        "-c",
        f"credential.{scope}.helper={helper_command}",
        "-c",
        "core.askPass=",
        "-c",
        "credential.interactive=false",
        # A redirect must not carry the credential to another host.
        "-c",
        "http.followRedirects=false",
        "-c",
        "protocol.allow=never",
        "-c",
        f"protocol.{protocol}.allow=always",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "submodule.recurse=false",
    )


class ProviderGitMaterializer:
    """Clones the bound repository from its GitHub, GitLab or Bitbucket connection."""

    # Tests clone a local bare repository by overriding this with ``file``.
    _protocol = "https"

    def __init__(
        self,
        connections: ConnectionRuntime,
        runner: SafeProcessRunner,
        *,
        helper_root: Path | None = None,
        url_builder: UrlBuilder = clone_url,
        resolve: Resolver = _resolve,
    ) -> None:
        root = Path(tempfile.gettempdir()) if helper_root is None else helper_root
        self._helper_root = root.resolve(strict=True)
        if not self._helper_root.is_dir():
            raise ValueError("credential helper root must be a directory")
        self._connections, self._runner, self._url = connections, runner, url_builder
        self._resolve = resolve
        self._git_checked = False

    def materialize(
        self,
        binding: GitRepositoryBinding,
        destination: Path,
        home: Path,
        default_branch: str,
        timeout_seconds: float,
        *,
        initiative_id: str | None = None,
    ) -> None:
        if not isinstance(initiative_id, str) or not initiative_id:
            raise _misconfigured()
        if fullmatch(_BRANCH, default_branch) is None or not valid_branch(default_branch):
            raise WorkspaceFailure("RESOURCE_NOT_FOUND")
        # The credential must not be written anywhere a workspace command can read.
        if self._helper_root.is_relative_to(destination.parent.resolve()):
            raise _misconfigured()
        deadline = monotonic() + timeout_seconds

        def call(endpoint: ConnectionEndpoint, secret: ConnectionSecret) -> None:
            self._clone(endpoint, secret, binding, destination, home, default_branch, deadline)

        try:
            self._connections.use(
                ResourceType.GIT_REPOSITORY,
                binding.connection_alias,
                initiative_id=initiative_id,
                write=False,
                call=call,
            )
        except WorkspaceFailure:
            raise
        except (ConnectionUnavailable, CredentialRejected):
            raise _misconfigured() from None
        except Exception:
            raise WorkspaceFailure("EXECUTION_FAILED") from None

    def _clone(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        binding: GitRepositoryBinding,
        destination: Path,
        home: Path,
        branch: str,
        deadline: float,
    ) -> None:
        url = self._url(endpoint, binding)
        parts = urlsplit(url)
        if (
            parts.scheme != self._protocol
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise _misconfigured()
        if parts.scheme == "https":
            host = (parts.hostname or "").lower()
            # Git is served from another host than the API for GitHub and Bitbucket; the
            # secret must name that host too before the credential is sent there.
            if (
                fullmatch(_HOST, host) is None
                or parts.port not in (None, 443)
                or secret.allowed_hosts is None
                or host not in secret.allowed_hosts
            ):
                raise _misconfigured()
        username, password = basic_credential(binding.provider, secret)
        pin = None
        if parts.scheme == "https":
            # Git would otherwise do its own DNS lookup, after ours, and could be answered
            # differently (rebinding) or with an internal address. Resolve once here under
            # the same policy as every provider API call, and make Git connect to exactly
            # those addresses.
            try:
                pin = pinned_addresses(host, resolve_public(host, 443, self._resolve))
            except (AddressNotAllowed, httpcore.ConnectError):
                raise _misconfigured() from None
            self._require_pinning_git(destination.parent, home)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise WorkspaceFailure("EXECUTION_TIMEOUT")
        if destination.is_symlink() or destination.exists():
            # Left by a refused first attempt; never reuse it.
            if destination.is_symlink() or not destination.is_dir():
                raise WorkspaceFailure("EXECUTION_FAILED")
            shutil.rmtree(destination)
        helper = CredentialHelper(self._helper_root, username, password)
        try:
            result = self._runner.run(
                (
                    "git",
                    *git_options(url, helper.command, self._protocol, pin),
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
                    branch,
                    "--",
                    url,
                    str(destination),
                ),
                cwd=destination.parent,
                home=home,
                timeout_seconds=remaining,
            )
            rejected = helper.rejected
        finally:
            helper.remove()
        if result.exit_code == 0:
            self._check_clean(destination, password)
            return
        stderr = result.stderr.lower()
        if rejected or "authentication failed" in stderr:
            raise CredentialRejected
        if "not found" in stderr:
            raise WorkspaceFailure("RESOURCE_NOT_FOUND")
        raise WorkspaceFailure("EXECUTION_FAILED")

    def _require_pinning_git(self, cwd: Path, home: Path) -> None:
        """Refuse to clone with a Git that would ignore the pinned addresses.

        An older Git silently ignores an unknown ``-c`` option and would resolve the name
        itself, so the version is checked rather than assumed. The agent image installs
        Debian's Git (2.39 or newer); its Dockerfile asserts the same floor at build time.
        """
        if self._git_checked:
            return
        result = self._runner.run(("git", "--version"), cwd=cwd, home=home, timeout_seconds=10)
        match = fullmatch(r"git version (\d+)\.(\d+)(?:\.\d+)?.*", result.stdout.strip(), DOTALL)
        if result.exit_code != 0 or match is None:
            raise WorkspaceFailure("RUNTIME_CONFIGURATION")
        if (int(match.group(1)), int(match.group(2))) < MINIMUM_GIT:
            raise WorkspaceFailure("RUNTIME_CONFIGURATION")
        self._git_checked = True

    @staticmethod
    def _check_clean(destination: Path, password: str) -> None:
        """Fail closed if the repository configuration somehow holds the credential."""
        config = destination / ".git" / "config"
        try:
            if config.is_symlink() or password in config.read_text("utf-8", errors="replace"):
                raise WorkspaceFailure("EXECUTION_FAILED")
        except OSError:
            raise WorkspaceFailure("EXECUTION_FAILED") from None
