"""Remote Git over the GitLab REST API (v4), for gitlab.com and self-managed instances.

The project is always addressed by its URL-encoded ``owner/repository`` path under
``<base_url>/api/v4``, never by an ID or link GitLab returned.

GitLab's REST API cannot move an existing branch to a commit: it can only create or delete
one. ``update_branch`` therefore never writes. It confirms a branch that already points at the
approved commit (pushed over the Git protocol) and refuses everything else, rather than
emulate a ref update with delete-and-create, which is neither atomic nor fast-forward-only.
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

from .live import LiveGitProvider, bounded_diff, conflict, page_number, record, records

# ``locked`` is a merge request in the middle of being merged.
_STATES = {"opened": "open", "locked": "open", "closed": "closed", "merged": "merged"}


def _branch(repository_id: str, item: dict) -> BranchInfo:
    return BranchInfo(
        repository_id=repository_id,
        name=item["name"],
        head_sha=item["commit"]["id"],
        protected=bool(item.get("protected", False)),
    )


def _merge_request(repository_id: str, item: dict) -> PullRequestInfo:
    return PullRequestInfo(
        repository_id=repository_id,
        number=item["iid"],
        title=text(item["title"]),
        state=_STATES[item["state"]],
        base_branch=item["target_branch"],
        head_branch=item["source_branch"],
        author_display=text((item.get("author") or {}).get("name")),
    )


def _change(item: dict) -> str:
    if item.get("new_file"):
        return "added"
    if item.get("deleted_file"):
        return "deleted"
    return "renamed" if item.get("renamed_file") else "modified"


def _line_counts(diff: str) -> tuple[int, int]:
    # GitLab returns hunks without file headers, so every +/- line is a changed line.
    lines = diff.splitlines()
    return (
        sum(1 for line in lines if line.startswith("+")),
        sum(1 for line in lines if line.startswith("-")),
    )


class GitLabProvider(LiveGitProvider):
    provider_id = "gitlab"

    def _target(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, context: GitProviderContext
    ) -> Upstream:
        return upstream(
            endpoint.base_url + "/api/v4",
            {"Authorization": bearer(secret.reveal("token")), "Accept": "application/json"},
            timeout=context.timeout_seconds,
            correlation_id=context.correlation_id,
        )

    @staticmethod
    def _project(context: GitProviderContext, *rest: str) -> tuple[str, ...]:
        # One segment: the HTTP boundary encodes the slash, which is how GitLab takes a path.
        return ("projects", f"{context.binding.owner}/{context.binding.repository}", *rest)

    def _read_branch(
        self, target: Upstream, context: GitProviderContext, repository_id: str, branch: str
    ) -> BranchInfo:
        reply = self._http.request(
            target, "GET", self._project(context, "repository", "branches", branch)
        )
        return _branch(repository_id, record(reply.body))

    def get_repository(
        self, context: GitProviderContext, request: GetRepositoryRequest
    ) -> RepositoryInfo:
        def call(target: Upstream) -> RepositoryInfo:
            body = record(self._http.request(target, "GET", self._project(context)).body)
            return RepositoryInfo(
                repository_id=request.repository_id,
                display_name=text(body["name"]),
                default_branch=body["default_branch"],
                archived=bool(body.get("archived", False)),
            )

        return self._use(context, call)

    def get_branch(self, context: GitProviderContext, request: GetBranchRequest) -> BranchInfo:
        return self._use(
            context,
            lambda target: self._read_branch(
                target, context, request.repository_id, request.branch
            ),
        )

    def list_branches(
        self, context: GitProviderContext, request: ListBranchesRequest
    ) -> BranchPage:
        page = page_number(request.cursor)

        def call(target: Upstream) -> BranchPage:
            reply = self._http.request(
                target,
                "GET",
                self._project(context, "repository", "branches"),
                params={"per_page": request.page_size, "page": page},
            )
            has_more = bool(reply.headers.get("x-next-page", "").strip())
            return BranchPage(
                repository_id=request.repository_id,
                branches=tuple(
                    _branch(request.repository_id, item) for item in records(reply.body)
                ),
                next_cursor=str(page + 1) if has_more else None,
                has_more=has_more,
            )

        return self._use(context, call)

    def get_diff(self, context: GitProviderContext, request: GetRemoteDiffRequest) -> RemoteDiff:
        def call(target: Upstream) -> RemoteDiff:
            reply = self._http.request(
                target,
                "GET",
                self._project(context, "repository", "compare"),
                # ``straight=false`` compares from the merge base, like a merge request does.
                params={"from": request.base_ref, "to": request.head_ref, "straight": "false"},
            )
            body = record(reply.body)
            entries = []
            incomplete = bool(body.get("compare_timeout"))
            for item in records(body.get("diffs") or []):
                diff = item.get("diff") or ""
                # A collapsed or oversized file comes back without its hunks.
                incomplete = incomplete or bool(item.get("too_large") or item.get("collapsed"))
                entries.append((item["new_path"], _change(item), *_line_counts(diff), diff))
            return bounded_diff(request, entries, incomplete=incomplete)

        return self._use(context, call)

    def get_pull_request(
        self, context: GitProviderContext, request: GetPullRequestRequest
    ) -> PullRequestInfo:
        def call(target: Upstream) -> PullRequestInfo:
            reply = self._http.request(
                target, "GET", self._project(context, "merge_requests", str(request.number))
            )
            return _merge_request(request.repository_id, record(reply.body))

        return self._use(context, call)

    def create_branch(
        self, context: GitProviderContext, request: CreateBranchRequest
    ) -> BranchInfo:
        def call(target: Upstream) -> BranchInfo:
            reply = self._http.request(
                target,
                "POST",
                self._project(context, "repository", "branches"),
                json_body={"branch": request.branch, "ref": request.source_branch},
            )
            return _branch(request.repository_id, record(reply.body))

        return self._use(context, call, write=True)

    def update_branch(
        self, context: GitProviderContext, request: UpdateBranchRequest
    ) -> BranchInfo:
        def call(target: Upstream) -> BranchInfo:
            current = self._read_branch(target, context, request.repository_id, request.branch)
            if current.head_sha != request.commit_sha:
                raise conflict()
            return current

        return self._use(context, call, write=True)

    def create_pull_request(
        self, context: GitProviderContext, request: CreatePullRequestRequest
    ) -> PullRequestInfo:
        def call(target: Upstream) -> PullRequestInfo:
            reply = self._http.request(
                target,
                "POST",
                self._project(context, "merge_requests"),
                json_body={
                    "source_branch": request.head_branch,
                    "target_branch": request.base_branch,
                    "title": request.title,
                    "description": request.description,
                },
            )
            return _merge_request(request.repository_id, record(reply.body))

        return self._use(context, call, write=True)

    def update_pull_request(
        self, context: GitProviderContext, request: UpdatePullRequestRequest
    ) -> PullRequestInfo:
        path = self._project(context, "merge_requests", str(request.number))

        def call(target: Upstream) -> PullRequestInfo:
            current = _merge_request(
                request.repository_id, record(self._http.request(target, "GET", path).body)
            )
            if current.head_branch != request.head_branch:
                raise conflict()
            patch = {}
            if request.title is not None:
                patch["title"] = request.title
            if request.description is not None:
                patch["description"] = request.description
            reply = self._http.request(target, "PUT", path, json_body=patch)
            return _merge_request(request.repository_id, record(reply.body))

        return self._use(context, call, write=True)
