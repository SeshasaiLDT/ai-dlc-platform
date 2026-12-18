"""Jira over the Jira Cloud REST API (v3), basic auth with a service account's API token.

Trust boundary: the site is the connection's ``base_url``; ``self`` links in responses are
never requested. Search text reaches Jira only as quoted JQL string literals behind a fixed
``project = "<key>"`` clause. Before any write to an existing issue the issue is re-read and
must still carry the requested key in the requested project, so an issue that was moved out
of the bound project is not written through its old key. Rich text crosses as plain text:
written as a minimal Atlassian Document Format document, read by flattening one.

The port has no "provider refused this request" code, so a 400/409/422 (an unknown
transition, a field the project does not accept) is reported as a malformed upstream response.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, TypeVar

from ai_dlc.adapters.connections.http import (
    ClientFactory,
    FailureKind,
    ProviderHttp,
    Upstream,
    basic,
    text,
    upstream,
    use_connection,
)
from ai_dlc.application.connections.runtime import ConnectionRuntime
from ai_dlc.application.jira.models import (
    AddJiraCommentRequest,
    CreateJiraIssueRequest,
    GetJiraIssueRequest,
    JiraCommentResult,
    JiraErrorCode,
    JiraIssueDetail,
    JiraIssueSummary,
    JiraSearchPage,
    JiraWriteResult,
    SearchJiraIssuesRequest,
    TransitionJiraIssueRequest,
    UpdateJiraIssueRequest,
)
from ai_dlc.application.jira.ports import JiraProviderContext, JiraProviderFailure
from ai_dlc.application.resource_bindings.models import ResourceType

T = TypeVar("T")

API = ("rest", "api", "3")
_SUMMARY_FIELDS = ("summary", "status", "issuetype", "priority", "assignee", "updated", "project")
_DETAIL_FIELDS = (*_SUMMARY_FIELDS, "description", "labels", "issuelinks")
_MAX_TEXT = 10000
_MAX_ADF_DEPTH = 32
_BLOCKS = frozenset(
    {
        "paragraph",
        "heading",
        "blockquote",
        "codeBlock",
        "listItem",
        "rule",
        "tableRow",
        "mediaSingle",
        "panel",
    }
)

_CODES = {
    FailureKind.UNAUTHORIZED: JiraErrorCode.UPSTREAM_AUTH_CONFIGURATION,
    FailureKind.FORBIDDEN: JiraErrorCode.UPSTREAM_AUTH_CONFIGURATION,
    FailureKind.NOT_FOUND: JiraErrorCode.RESOURCE_NOT_FOUND,
    FailureKind.REJECTED: JiraErrorCode.MALFORMED_UPSTREAM_RESPONSE,
    FailureKind.RATE_LIMITED: JiraErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.UPSTREAM: JiraErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.UNREACHABLE: JiraErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.TIMEOUT: JiraErrorCode.UPSTREAM_TIMEOUT,
    FailureKind.MALFORMED: JiraErrorCode.MALFORMED_UPSTREAM_RESPONSE,
}


def to_adf(value: str) -> dict:
    """Plain text as the smallest valid document: one paragraph per line."""
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []}
            for line in value.split("\n")
        ],
    }


def from_adf(document: Any, limit: int = _MAX_TEXT) -> str | None:
    """The text of an ADF document, bounded in depth and length. Marks and media are dropped."""
    if document is None:
        return None
    if isinstance(document, str):
        return document[:limit]
    parts: list[str] = []

    def walk(node: Any, depth: int) -> None:
        if not isinstance(node, dict) or depth > _MAX_ADF_DEPTH or sum(map(len, parts)) > limit:
            return
        kind = node.get("type")
        attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
        if kind == "text":
            parts.append(str(node.get("text", "")))
        elif kind == "hardBreak":
            parts.append("\n")
        elif kind in ("mention", "emoji", "status", "date"):
            parts.append(str(attrs.get("text") or attrs.get("shortName") or ""))
        elif kind in ("inlineCard", "blockCard"):
            parts.append(str(attrs.get("url") or ""))
        content = node.get("content")
        for child in content if isinstance(content, list) else ():
            walk(child, depth + 1)
        if kind == "paragraph" and not content:
            parts.append("\n")  # an empty paragraph is a blank line
        elif kind in _BLOCKS and parts and not parts[-1].endswith("\n"):
            parts.append("\n")

    walk(document, 0)
    return "".join(parts).strip()[:limit]


def jql_string(value: str) -> str:
    """A JQL string literal. Control characters cannot be escaped, so they become spaces."""
    cleaned = "".join(char if char.isprintable() else " " for char in value)
    return '"' + cleaned.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _name(value: Any, key: str = "name") -> str | None:
    return text(value.get(key)) if isinstance(value, dict) else None


def _summary_fields(issue: dict) -> dict:
    fields = issue["fields"]
    return {
        "issue_key": issue["key"],
        "project_key": fields["project"]["key"],
        "issue_type": _name(fields["issuetype"]),
        "summary": text(fields["summary"]),
        "status": _name(fields["status"]),
        "priority": _name(fields.get("priority")),
        "assignee_display": _name(fields.get("assignee"), "displayName"),
        "updated_at": datetime.fromisoformat(fields["updated"]),
    }


def _detail(issue: dict) -> JiraIssueDetail:
    fields = issue["fields"]
    linked = []
    for link in fields.get("issuelinks") or []:
        other = link.get("inwardIssue") or link.get("outwardIssue") or {}
        if isinstance(other.get("key"), str):
            linked.append(other["key"])
    return JiraIssueDetail(
        **_summary_fields(issue),
        description=from_adf(fields.get("description")),
        labels=tuple(filter(None, (text(item) for item in fields.get("labels") or [])))[:50],
        linked_issue_keys=tuple(dict.fromkeys(linked))[:50],
    )


class JiraCloudProvider:
    provider_id = "jira"

    def __init__(self, runtime: ConnectionRuntime, client_factory: ClientFactory) -> None:
        self._runtime = runtime
        self._http = ProviderHttp(client_factory)

    def _use(
        self, context: JiraProviderContext, call: Callable[[Upstream], T], *, write: bool = False
    ) -> T:
        return use_connection(
            self._runtime,
            ResourceType.JIRA,
            self.provider_id,
            context,
            write=write,
            call=lambda endpoint, secret: call(
                upstream(
                    endpoint.base_url,
                    {
                        "Authorization": basic(secret.reveal("username"), secret.reveal("token")),
                        "Accept": "application/json",
                    },
                    timeout=context.timeout_seconds,
                    correlation_id=context.correlation_id,
                )
            ),
            failure=lambda kind: JiraProviderFailure(_CODES[kind]),
        )

    def _issue(self, target: Upstream, issue_key: str, fields: tuple[str, ...]) -> dict:
        reply = self._http.request(
            target, "GET", (*API, "issue", issue_key), params={"fields": ",".join(fields)}
        )
        if not isinstance(reply.body, dict):
            raise ValueError("expected an issue object")
        return reply.body

    def _in_scope(self, target: Upstream, project_key: str, issue_key: str) -> JiraWriteResult:
        """The issue's current state, only if it still is this key in this project."""
        issue = self._issue(target, issue_key, ("status", "project"))
        if issue["key"] != issue_key or issue["fields"]["project"]["key"] != project_key:
            raise JiraProviderFailure(JiraErrorCode.RESOURCE_NOT_FOUND)
        return JiraWriteResult(
            issue_key=issue_key, project_key=project_key, status=_name(issue["fields"]["status"])
        )

    def get_issue(
        self, context: JiraProviderContext, request: GetJiraIssueRequest
    ) -> JiraIssueDetail:
        return self._use(
            context, lambda target: _detail(self._issue(target, request.issue_key, _DETAIL_FIELDS))
        )

    def search_issues(
        self, context: JiraProviderContext, request: SearchJiraIssuesRequest
    ) -> JiraSearchPage:
        clauses = [f"project = {jql_string(request.project_key)}"]
        if request.text is not None:
            clauses.append(f"text ~ {jql_string(request.text)}")
        if request.status is not None:
            clauses.append(f"status = {jql_string(request.status)}")
        if request.issue_type is not None:
            clauses.append(f"issuetype = {jql_string(request.issue_type)}")
        if request.assignee is not None:
            clauses.append(f"assignee = {jql_string(request.assignee)}")
        clauses.extend(f"labels = {jql_string(label)}" for label in request.labels)
        body: dict[str, object] = {
            "jql": " AND ".join(clauses) + " ORDER BY key ASC",
            "maxResults": request.page_size,
            "fields": list(_SUMMARY_FIELDS),
        }
        if request.cursor is not None:
            body["nextPageToken"] = request.cursor

        def call(target: Upstream) -> JiraSearchPage:
            # POST keeps the query out of URLs and access logs; it reads and changes nothing.
            reply = self._http.request(target, "POST", (*API, "search", "jql"), json_body=body)
            token = reply.body.get("nextPageToken")
            return JiraSearchPage(
                issues=tuple(
                    JiraIssueSummary(**_summary_fields(issue)) for issue in reply.body["issues"]
                ),
                next_cursor=token or None,
                has_more=bool(token),
            )

        return self._use(context, call)

    def create_issue(
        self, context: JiraProviderContext, request: CreateJiraIssueRequest
    ) -> JiraWriteResult:
        fields: dict[str, object] = {
            "project": {"key": request.project_key},
            "issuetype": {"name": request.issue_type},
            "summary": request.summary,
        }
        if request.description is not None:
            fields["description"] = to_adf(request.description)

        def call(target: Upstream) -> JiraWriteResult:
            reply = self._http.request(
                target, "POST", (*API, "issue"), json_body={"fields": fields}
            )
            return self._in_scope(target, request.project_key, reply.body["key"])

        return self._use(context, call, write=True)

    def update_issue(
        self, context: JiraProviderContext, request: UpdateJiraIssueRequest
    ) -> JiraWriteResult:
        fields: dict[str, object] = {}
        if request.summary is not None:
            fields["summary"] = request.summary
        if request.description is not None:
            fields["description"] = to_adf(request.description)

        def call(target: Upstream) -> JiraWriteResult:
            current = self._in_scope(target, request.project_key, request.issue_key)
            self._http.request(
                target, "PUT", (*API, "issue", request.issue_key), json_body={"fields": fields}
            )
            return current

        return self._use(context, call, write=True)

    def transition_issue(
        self, context: JiraProviderContext, request: TransitionJiraIssueRequest
    ) -> JiraWriteResult:
        def call(target: Upstream) -> JiraWriteResult:
            self._in_scope(target, request.project_key, request.issue_key)
            self._http.request(
                target,
                "POST",
                (*API, "issue", request.issue_key, "transitions"),
                json_body={"transition": {"id": request.transition_id}},
            )
            # The transition answers 204; the status it led to has to be read.
            return self._in_scope(target, request.project_key, request.issue_key)

        return self._use(context, call, write=True)

    def add_comment(
        self, context: JiraProviderContext, request: AddJiraCommentRequest
    ) -> JiraCommentResult:
        def call(target: Upstream) -> JiraCommentResult:
            self._in_scope(target, request.project_key, request.issue_key)
            reply = self._http.request(
                target,
                "POST",
                (*API, "issue", request.issue_key, "comment"),
                json_body={"body": to_adf(request.body)},
            )
            return JiraCommentResult(
                issue_key=request.issue_key,
                project_key=request.project_key,
                comment_id=str(reply.body["id"]),
                created_at=datetime.fromisoformat(reply.body["created"]),
            )

        return self._use(context, call, write=True)
