"""Remote Git over the GitHub REST API (v3, version 2022-11-28).

Every path is ``/repos/{owner}/{repository}/...`` built from the binding; nothing GitHub
returns (``url``, ``html_url``, ``Link`` targets) is ever requested. A branch is moved only
with ``force: false``, so GitHub itself refuses anything that is not a fast-forward.
"""

from __future__ import annotations

from ai_dlc.adapters.connections.http import Upstream, bearer, text, upstream
from ai_dlc.application.connections.ports import ConnectionEndpoint
from ai_dlc.application.git_remote.models import (
    BranchInfo,
    BranchPage,
    CreateBranchRequest,
    CreatePullRequestRequest,
    GetBranchRequest,
    GetPullRequestRequest,
    GetRemoteDiffRequest,
    GetRepositoryRequest,
    ListBranchesRequest,
    PullRequestInfo,
    RemoteDiff,
    RepositoryInfo,
    UpdateBranchRequest,
    UpdatePullRequestRequest,
)
from ai_dlc.application.git_remote.ports import GitProviderContext
from ai_dlc.application.secrets import ConnectionSecret

from .live import (
    LiveGitProvider,
    bounded_diff,
    conflict,
    page_number,
    record,
    records,
    ref_segments,
)

_CHANGES = {"added": "added", "copied": "added", "removed": "deleted", "renamed": "renamed"}


def _pull_request(repository_id: str, item: dict) -> PullRequestInfo:
    merged = bool(item.get("merged")) or item.get("merged_at") is not None
    return PullRequestInfo(
        repository_id=repository_id,
        number=item["number"],
        title=text(item["title"]),
        state="merged" if merged else item["state"],
        base_branch=item["base"]["ref"],
        head_branch=item["head"]["ref"],
        author_display=text((item.get("user") or {}).get("login")),
    )


class GitHubProvider(LiveGitProvider):
    provider_id = "github"

    def _target(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, context: GitProviderContext
    ) -> Upstream:
        return upstream(
            endpoint.base_url,
            {
                "Authorization": bearer(secret.reveal("token")),
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=context.timeout_seconds,
            correlation_id=context.correlation_id,
        )

    @staticmethod
    def _repo(context: GitProviderContext, *rest: str) -> tuple[str, ...]:
        return ("repos", context.binding.owner, context.binding.repository, *rest)

    def _head_sha(self, target: Upstream, context: GitProviderContext, branch: str) -> str:
        reply = self._http.request(
            target, "GET", self._repo(context, "git", "ref", "heads", *ref_segments(branch))
        )
        body = record(reply.body)
        if body["ref"] != f"refs/heads/{branch}":
            raise ValueError("ref differs from the requested branch")
        return body["object"]["sha"]

    def get_repository(
        self, context: GitProviderContext, request: GetRepositoryRequest
    ) -> RepositoryInfo:
        def call(target: Upstream) -> RepositoryInfo:
            body = record(self._http.request(target, "GET", self._repo(context)).body)
            return RepositoryInfo(
                repository_id=request.repository_id,
                display_name=text(body["name"]),
                default_branch=body["default_branch"],
                archived=bool(body.get("archived", False)),
            )

        return self._use(context, call)

    def get_branch(self, context: GitProviderContext, request: GetBranchRequest) -> BranchInfo:
        def call(target: Upstream) -> BranchInfo:
            reply = self._http.request(
                target, "GET", self._repo(context, "branches", *ref_segments(request.branch))
            )
            body = record(reply.body)
            return BranchInfo(
                repository_id=request.repository_id,
                name=body["name"],
                head_sha=body["commit"]["sha"],
                protected=bool(body.get("protected", False)),
            )

        return self._use(context, call)

    def list_branches(
        self, context: GitProviderContext, request: ListBranchesRequest
    ) -> BranchPage:
        page = page_number(request.cursor)

        def call(target: Upstream) -> BranchPage:
            reply = self._http.request(
                target,
                "GET",
                self._repo(context, "branches"),
                params={"per_page": request.page_size, "page": page},
            )
            has_more = 'rel="next"' in reply.headers.get("link", "")
            return BranchPage(
                repository_id=request.repository_id,
                branches=tuple(
                    BranchInfo(
                        repository_id=request.repository_id,
                        name=item["name"],
                        head_sha=item["commit"]["sha"],
                        protected=bool(item.get("protected", False)),
                    )
                    for item in records(reply.body)
                ),
                next_cursor=str(page + 1) if has_more else None,
                has_more=has_more,
            )

        return self._use(context, call)

    def get_diff(self, context: GitProviderContext, request: GetRemoteDiffRequest) -> RemoteDiff:
        *base, base_last = ref_segments(request.base_ref)
        head_first, *head = ref_segments(request.head_ref)

        def call(target: Upstream) -> RemoteDiff:
            # ``per_page`` pages the commits, which are not used; the changed files (at most
            # 300) are returned whole on the first page.
            reply = self._http.request(
                target,
                "GET",
                self._repo(context, "compare", *base, f"{base_last}...{head_first}", *head),
                params={"per_page": 1},
            )
            files = records(record(reply.body).get("files") or [])
            return bounded_diff(
                request,
                [
                    (
                        item["filename"],
                        _CHANGES.get(item["status"], "modified"),
                        item["additions"],
                        item["deletions"],
                        item.get("patch"),
                    )
                    for item in files
                ],
            )

        return self._use(context, call)

    def get_pull_request(
        self, context: GitProviderContext, request: GetPullRequestRequest
    ) -> PullRequestInfo:
        def call(target: Upstream) -> PullRequestInfo:
            reply = self._http.request(
                target, "GET", self._repo(context, "pulls", str(request.number))
            )
            return _pull_request(request.repository_id, record(reply.body))

        return self._use(context, call)

    def create_branch(
        self, context: GitProviderContext, request: CreateBranchRequest
    ) -> BranchInfo:
        def call(target: Upstream) -> BranchInfo:
            sha = self._head_sha(target, context, request.source_branch)
            reply = self._http.request(
                target,
                "POST",
                self._repo(context, "git", "refs"),
                json_body={"ref": f"refs/heads/{request.branch}", "sha": sha},
            )
            body = record(reply.body)
            if body["ref"] != f"refs/heads/{request.branch}":
                raise ValueError("created ref differs from the requested branch")
            return BranchInfo(
                repository_id=request.repository_id,
                name=request.branch,
                head_sha=body["object"]["sha"],
            )

        return self._use(context, call, write=True)

    def update_branch(
        self, context: GitProviderContext, request: UpdateBranchRequest
    ) -> BranchInfo:
        def call(target: Upstream) -> BranchInfo:
            if self._head_sha(target, context, request.branch) != request.expected_head_sha:
                raise conflict()
            # GitHub has no compare-and-swap on a ref. The check above plus ``force: false``
            # means a concurrent push can only make this a refused non-fast-forward.
            reply = self._http.request(
                target,
                "PATCH",
                self._repo(context, "git", "refs", "heads", *ref_segments(request.branch)),
                json_body={"sha": request.commit_sha, "force": False},
            )
            body = record(reply.body)
            if body["ref"] != f"refs/heads/{request.branch}":
                raise ValueError("updated ref differs from the requested branch")
            return BranchInfo(
                repository_id=request.repository_id,
                name=request.branch,
                head_sha=body["object"]["sha"],
            )

        return self._use(context, call, write=True)

    def create_pull_request(
        self, context: GitProviderContext, request: CreatePullRequestRequest
    ) -> PullRequestInfo:
        def call(target: Upstream) -> PullRequestInfo:
            reply = self._http.request(
                target,
                "POST",
                self._repo(context, "pulls"),
                json_body={
                    "title": request.title,
                    "head": request.head_branch,
                    "base": request.base_branch,
                    "body": request.description,
                },
            )
            return _pull_request(request.repository_id, record(reply.body))

        return self._use(context, call, write=True)

    def update_pull_request(
        self, context: GitProviderContext, request: UpdatePullRequestRequest
    ) -> PullRequestInfo:
        path = self._repo(context, "pulls", str(request.number))

        def call(target: Upstream) -> PullRequestInfo:
            current = _pull_request(
                request.repository_id, record(self._http.request(target, "GET", path).body)
            )
            if current.head_branch != request.head_branch:
                raise conflict()
            patch = {}
            if request.title is not None:
                patch["title"] = request.title
            if request.description is not None:
                patch["body"] = request.description
            reply = self._http.request(target, "PATCH", path, json_body=patch)
            return _pull_request(request.repository_id, record(reply.body))

        return self._use(context, call, write=True)
