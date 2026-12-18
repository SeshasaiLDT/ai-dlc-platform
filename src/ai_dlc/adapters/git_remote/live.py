"""What the live remote Git adapters share, and the registry that selects one.

Trust boundary: an adapter receives a resolved binding (connection alias, owner, repository)
and a validated request. It reaches its provider only through ``ConnectionRuntime``, which
refuses a missing, disabled, unassigned or read-only connection before any credential is read,
and it reports nothing but a ``GitProviderFailure`` code.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from ai_dlc.adapters.connections.http import (
    ClientFactory,
    FailureKind,
    ProviderHttp,
    Upstream,
    use_connection,
)
from ai_dlc.application.connections.ports import ConnectionEndpoint
from ai_dlc.application.connections.runtime import ConnectionRuntime
from ai_dlc.application.git_remote.models import (
    DiffFile,
    GetRemoteDiffRequest,
    GitErrorCode,
    RemoteDiff,
)
from ai_dlc.application.git_remote.ports import (
    GitProviderContext,
    GitProviderFailure,
    RemoteGitProvider,
)
from ai_dlc.application.resource_bindings.models import ResourceType
from ai_dlc.application.secrets import ConnectionSecret
from ai_dlc.domain.initiative.enums import GitProvider as GitProviderType

T = TypeVar("T")

MAX_DIFF_FILES = 100
_MAX_PATCH_BYTES = 4096
_MAX_PATCHES_BYTES = 32768

_CODES = {
    FailureKind.UNAUTHORIZED: GitErrorCode.UPSTREAM_AUTH_CONFIGURATION,
    FailureKind.FORBIDDEN: GitErrorCode.UPSTREAM_AUTH_CONFIGURATION,
    FailureKind.NOT_FOUND: GitErrorCode.RESOURCE_NOT_FOUND,
    FailureKind.REJECTED: GitErrorCode.INVALID_ARGUMENT,
    FailureKind.RATE_LIMITED: GitErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.UPSTREAM: GitErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.UNREACHABLE: GitErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.TIMEOUT: GitErrorCode.UPSTREAM_TIMEOUT,
    FailureKind.MALFORMED: GitErrorCode.MALFORMED_UPSTREAM_RESPONSE,
}


def conflict() -> GitProviderFailure:
    return GitProviderFailure(GitErrorCode.INVALID_ARGUMENT)


def page_number(cursor: str | None) -> int:
    """Branch cursors are the provider's 1-based page number."""
    if cursor is None:
        return 1
    if not cursor.isascii() or not cursor.isdigit() or not 1 <= int(cursor) <= 100000:
        raise conflict()
    return int(cursor)


def ref_segments(branch: str) -> tuple[str, ...]:
    """A branch as path segments: each piece is still percent-encoded by the HTTP boundary."""
    return tuple(branch.split("/"))


def bounded_diff(
    request: GetRemoteDiffRequest,
    entries: Sequence[tuple[str, str, int, int, str | None]],
    *,
    total: int | None = None,
    incomplete: bool = False,
) -> RemoteDiff:
    """``(path, change, additions, deletions, patch)`` rows cut to the model's limits."""
    files: list[DiffFile] = []
    budget = _MAX_PATCHES_BYTES
    patches_truncated = incomplete
    for path, change, additions, deletions, patch in entries[:MAX_DIFF_FILES]:
        if not patch:
            patch = None
        else:
            size = len(patch.encode("utf-8"))
            if size > _MAX_PATCH_BYTES or size > budget:
                patch, patches_truncated = None, True
            else:
                budget -= size
        files.append(
            DiffFile(
                path=path, change=change, additions=additions, deletions=deletions, patch=patch
            )
        )
    count = max(total or 0, len(entries))
    omitted = count - len(files)
    return RemoteDiff(
        repository_id=request.repository_id,
        base_ref=request.base_ref,
        head_ref=request.head_ref,
        files=tuple(files),
        changed_file_count=count,
        omitted_file_count=omitted,
        patches_truncated=patches_truncated,
        truncated=omitted > 0 or patches_truncated,
    )


def record(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def records(value: Any) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError("expected a JSON array of objects")
    return value


class LiveGitProvider:
    """Runs one operation against one provider through the connection runtime."""

    provider_id: str

    def __init__(self, runtime: ConnectionRuntime, client_factory: ClientFactory) -> None:
        self._runtime = runtime
        self._http = ProviderHttp(client_factory)

    def _target(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, context: GitProviderContext
    ) -> Upstream:
        raise NotImplementedError

    def _use(
        self, context: GitProviderContext, call: Callable[[Upstream], T], *, write: bool = False
    ) -> T:
        return use_connection(
            self._runtime,
            ResourceType.GIT_REPOSITORY,
            self.provider_id,
            context,
            write=write,
            call=lambda endpoint, secret: call(self._target(endpoint, secret, context)),
            failure=lambda kind: GitProviderFailure(_CODES[kind]),
        )


class LiveGitProviderRegistry:
    def __init__(self, runtime: ConnectionRuntime, client_factory: ClientFactory) -> None:
        # Imported here because the adapters build on the helpers above.
        from .bitbucket import BitbucketCloudProvider
        from .github import GitHubProvider
        from .gitlab import GitLabProvider

        self._providers: dict[GitProviderType, RemoteGitProvider] = {
            GitProviderType.GITHUB: GitHubProvider(runtime, client_factory),
            GitProviderType.GITLAB: GitLabProvider(runtime, client_factory),
            GitProviderType.BITBUCKET: BitbucketCloudProvider(runtime, client_factory),
        }

    def get(self, provider: GitProviderType) -> RemoteGitProvider | None:
        return self._providers.get(provider)
