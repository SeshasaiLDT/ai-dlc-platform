"""Remote Git over the Bitbucket Cloud REST API (2.0).

Every path is ``<base_url>/2.0/repositories/{workspace}/{slug}/...`` built from the binding.
Bitbucket pages with a ``next`` URL; it is only ever read as "there is another page" and the
next request is rebuilt here with a page number, so a response cannot choose a destination.

Like GitLab, Bitbucket Cloud has no API that moves an existing branch to a commit, so
``update_branch`` never writes: it confirms a branch already at the approved commit and
refuses everything else. Diffs are compared by commit hash (branch names with slashes are not
reliable inside a diff spec) and carry counts only, not patch text.
"""

from __future__ import annotations

from ai_dlc.adapters.connections.http import Upstream, basic, bearer, text, upstream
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
    MAX_DIFF_FILES,
    LiveGitProvider,
    bounded_diff,
    conflict,
    page_number,
    record,
    records,
    ref_segments,
)

_STATES = {"OPEN": "open", "MERGED": "merged", "DECLINED": "closed", "SUPERSEDED": "closed"}
_CHANGES = {"added": "added", "removed": "deleted", "renamed": "renamed"}
# Enough to count a very large change set without reading pages for ever.
_MAX_DIFFSTAT_PAGES = 10


def authorization(secret: ConnectionSecret) -> str:
    if secret.has("token"):
        return bearer(secret.reveal("token"))
    return basic(secret.reveal("username"), secret.reveal("password"))


def _branch(repository_id: str, item: dict) -> BranchInfo:
    return BranchInfo(
        repository_id=repository_id, name=item["name"], head_sha=item["target"]["hash"]
    )


def _pull_request(repository_id: str, item: dict) -> PullRequestInfo:
    return PullRequestInfo(
        repository_id=repository_id,
        number=item["id"],
        title=text(item["title"]),
        state=_STATES[item["state"]],
        base_branch=item["destination"]["branch"]["name"],
        head_branch=item["source"]["branch"]["name"],
        author_display=text((item.get("author") or {}).get("display_name")),
    )


class BitbucketCloudProvider(LiveGitProvider):
    provider_id = "bitbucket"

    def _target(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, context: GitProviderContext
    ) -> Upstream:
        return upstream(
            endpoint.base_url + "/2.0",
            {"Authorization": authorization(secret), "Accept": "application/json"},
            timeout=context.timeout_seconds,
            correlation_id=context.correlation_id,
        )

    @staticmethod
    def _repo(context: GitProviderContext, *rest: str) -> tuple[str, ...]:
        return ("repositories", context.binding.owner, context.binding.repository, *rest)

    def _read_branch(
        self, target: Upstream, context: GitProviderContext, repository_id: str, branch: str
    ) -> BranchInfo:
        reply = self._http.request(
            target, "GET", self._repo(context, "refs", "branches", *ref_segments(branch))
        )
        return _branch(repository_id, record(reply.body))

    def get_repository(
        self, context: GitProviderContext, request: GetRepositoryRequest
    ) -> RepositoryInfo:
        def call(target: Upstream) -> RepositoryInfo:
            body = record(self._http.request(target, "GET", self._repo(context)).body)
            return RepositoryInfo(
                repository_id=request.repository_id,
                display_name=text(body["name"]),
                default_branch=body["mainbranch"]["name"],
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
                self._repo(context, "refs", "branches"),
                params={"pagelen": request.page_size, "page": page, "sort": "name"},
            )
            body = record(reply.body)
            has_more = bool(body.get("next"))
            return BranchPage(
                repository_id=request.repository_id,
                branches=tuple(
                    _branch(request.repository_id, item) for item in records(body["values"])
                ),
                next_cursor=str(page + 1) if has_more else None,
                has_more=has_more,
            )

        return self._use(context, call)

    def get_diff(self, context: GitProviderContext, request: GetRemoteDiffRequest) -> RemoteDiff:
        def call(target: Upstream) -> RemoteDiff:
            base = self._read_branch(target, context, request.repository_id, request.base_ref)
            head = self._read_branch(target, context, request.repository_id, request.head_ref)
            entries: list[tuple[str, str, int, int, str | None]] = []
            total = 0
            for page in range(1, _MAX_DIFFSTAT_PAGES + 1):
                reply = self._http.request(
                    target,
                    "GET",
                    # Bitbucket's spec is source first: the changes ``head`` adds to ``base``.
                    self._repo(context, "diffstat", f"{head.head_sha}..{base.head_sha}"),
                    params={"pagelen": MAX_DIFF_FILES, "page": page},
                )
                body = record(reply.body)
                values = records(body["values"])
                total += len(values)
                for item in values[: MAX_DIFF_FILES - len(entries)]:
                    side = item.get("new") or item["old"]
                    entries.append(
                        (
                            side["path"],
                            _CHANGES.get(item["status"], "modified"),
                            item.get("lines_added") or 0,
                            item.get("lines_removed") or 0,
                            None,
                        )
                    )
                if isinstance(body.get("size"), int):
                    total = max(total, body["size"])
                if not body.get("next") or not values:
                    break
            return bounded_diff(request, entries, total=total)

        return self._use(context, call)

    def get_pull_request(
        self, context: GitProviderContext, request: GetPullRequestRequest
    ) -> PullRequestInfo:
        def call(target: Upstream) -> PullRequestInfo:
            reply = self._http.request(
                target, "GET", self._repo(context, "pullrequests", str(request.number))
            )
            return _pull_request(request.repository_id, record(reply.body))

        return self._use(context, call)

    def create_branch(
        self, context: GitProviderContext, request: CreateBranchRequest
    ) -> BranchInfo:
        def call(target: Upstream) -> BranchInfo:
            source = self._read_branch(
                target, context, request.repository_id, request.source_branch
            )
            reply = self._http.request(
                target,
                "POST",
                self._repo(context, "refs", "branches"),
                json_body={"name": request.branch, "target": {"hash": source.head_sha}},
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
                self._repo(context, "pullrequests"),
                json_body={
                    "title": request.title,
                    "description": request.description,
                    "source": {"branch": {"name": request.head_branch}},
                    "destination": {"branch": {"name": request.base_branch}},
                },
            )
            return _pull_request(request.repository_id, record(reply.body))

        return self._use(context, call, write=True)

    def update_pull_request(
        self, context: GitProviderContext, request: UpdatePullRequestRequest
    ) -> PullRequestInfo:
        path = self._repo(context, "pullrequests", str(request.number))

        def call(target: Upstream) -> PullRequestInfo:
            current = _pull_request(
                request.repository_id, record(self._http.request(target, "GET", path).body)
            )
            if current.head_branch != request.head_branch:
                raise conflict()
            # A PUT without a title is refused, so an unchanged title is sent back as it is.
            patch = {"title": request.title or current.title}
            if request.description is not None:
                patch["description"] = request.description
            reply = self._http.request(target, "PUT", path, json_body=patch)
            return _pull_request(request.repository_id, record(reply.body))

        return self._use(context, call, write=True)
