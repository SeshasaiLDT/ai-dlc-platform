"""ServiceNow over the Table API, with basic auth or OAuth client credentials.

Trust boundary: the instance is the connection's ``base_url`` and the table is chosen from a
fixed map of the two logical record types, never from a request or a response. Filter values
reach ServiceNow inside an encoded query, whose ``^`` separator cannot be escaped; a value
containing it (or a control character) is never sent and simply matches nothing. An instance
may ignore a query term it does not understand and return more rows, so the governed service's
own check of every returned row against the typed filters stays the authority.

Values are read with ``sysparm_display_value=all``: labels (state, group, people) come from
the display value, identifiers and UTC timestamps from the stored one. An OAuth access token
is held in memory by this adapter until shortly before it expires and is never logged.

The port has no "provider refused this request" code, so a 400/409/422 is reported as a
malformed upstream response.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from time import monotonic
from typing import Any, TypeVar

from ai_dlc.adapters.connections.http import (
    ClientFactory,
    FailureKind,
    HttpFailure,
    ProviderHttp,
    Upstream,
    basic,
    bearer,
    text,
    use_connection,
)
from ai_dlc.application.connections.ports import ConnectionEndpoint
from ai_dlc.application.connections.runtime import ConnectionRuntime
from ai_dlc.application.resource_bindings.models import ResourceType
from ai_dlc.application.secrets import ConnectionSecret, CredentialRejected
from ai_dlc.application.servicenow.models import (
    AddServiceNowCommentRequest,
    CreateServiceNowRecordRequest,
    GetServiceNowRecordRequest,
    JournalChannel,
    RecordType,
    SearchServiceNowRecordsRequest,
    ServiceNowErrorCode,
    ServiceNowJournalResult,
    ServiceNowRecordDetail,
    ServiceNowRecordSummary,
    ServiceNowSearchPage,
    ServiceNowWriteResult,
    UpdateServiceNowRecordRequest,
)
from ai_dlc.application.servicenow.ports import (
    ServiceNowProviderContext,
    ServiceNowProviderFailure,
)

T = TypeVar("T")

#: The only tables this adapter can name, and the field holding each one's requester.
TABLES: dict[RecordType, tuple[str, str]] = {
    RecordType.INCIDENT: ("incident", "caller_id"),
    RecordType.REQUEST: ("sc_request", "requested_for"),
}
_FIELDS = (
    "sys_id",
    "number",
    "short_description",
    "description",
    "state",
    "priority",
    "assignment_group",
    "assigned_to",
    "sys_updated_on",
    "sys_mod_count",
)
_JOURNAL_FIELDS = {JournalChannel.COMMENT: "comments", JournalChannel.WORK_NOTE: "work_notes"}
_TOKEN_MARGIN_SECONDS = 30.0
_DEFAULT_TOKEN_SECONDS = 300.0

_CODES = {
    FailureKind.UNAUTHORIZED: ServiceNowErrorCode.UPSTREAM_AUTH_CONFIGURATION,
    FailureKind.FORBIDDEN: ServiceNowErrorCode.UPSTREAM_AUTH_CONFIGURATION,
    FailureKind.NOT_FOUND: ServiceNowErrorCode.RESOURCE_NOT_FOUND,
    FailureKind.REJECTED: ServiceNowErrorCode.MALFORMED_UPSTREAM_RESPONSE,
    FailureKind.RATE_LIMITED: ServiceNowErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.UPSTREAM: ServiceNowErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.UNREACHABLE: ServiceNowErrorCode.TRANSIENT_UPSTREAM_FAILURE,
    FailureKind.TIMEOUT: ServiceNowErrorCode.UPSTREAM_TIMEOUT,
    FailureKind.MALFORMED: ServiceNowErrorCode.MALFORMED_UPSTREAM_RESPONSE,
}


def uses_oauth(secret: ConnectionSecret) -> bool:
    return secret.has("client_id") and secret.has("client_secret")


class ServiceNowAuth:
    """The ``Authorization`` value for a connection; caches OAuth tokens per secret version."""

    def __init__(self, http: ProviderHttp) -> None:
        self._http = http
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}
        self._lock = Lock()

    def header(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        *,
        deadline: float,
        fresh: bool = False,
    ) -> str:
        if not uses_oauth(secret):
            return basic(secret.reveal("username"), secret.reveal("password"))
        key = (endpoint.connection_id, secret.version_id)
        with self._lock:
            cached = None if fresh else self._tokens.get(key)
        if cached is not None and monotonic() < cached[1]:
            return bearer(cached[0])
        refused = False
        try:
            reply = self._http.request(
                Upstream(endpoint.base_url, {"Accept": "application/json"}, deadline),
                "POST",
                ("oauth_token.do",),
                form={
                    "grant_type": "client_credentials",
                    "client_id": secret.reveal("client_id"),
                    "client_secret": secret.reveal("client_secret"),
                },
            )
        except HttpFailure as exc:
            # The token endpoint answers 400/401 (invalid_client) for a refused application.
            if exc.kind is not FailureKind.REJECTED:
                raise
            refused = True
        if refused:
            raise CredentialRejected()
        token = reply.body["access_token"]
        if not isinstance(token, str) or not token:
            raise ValueError("token response without an access token")
        lifetime = reply.body.get("expires_in")
        if type(lifetime) not in (int, float) or lifetime <= 0:
            lifetime = _DEFAULT_TOKEN_SECONDS
        with self._lock:
            self._tokens = {
                # One token per connection: a rotated secret's old token is dropped.
                **{k: v for k, v in self._tokens.items() if k[0] != endpoint.connection_id},
                key: (token, monotonic() + max(0.0, lifetime - _TOKEN_MARGIN_SECONDS)),
            }
        return bearer(token)

    def authorized(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        *,
        timeout: float,
        correlation_id: str,
        call: Callable[[Upstream], T],
    ) -> T:
        """Run ``call``; a cached OAuth token that is refused is replaced exactly once."""
        deadline = monotonic() + timeout
        attempts = (False, True) if uses_oauth(secret) else (False,)
        for fresh in attempts:
            headers = {
                "Authorization": self.header(endpoint, secret, deadline=deadline, fresh=fresh),
                "Accept": "application/json",
            }
            try:
                return call(Upstream(endpoint.base_url, headers, deadline, correlation_id))
            except CredentialRejected:
                if fresh is attempts[-1]:
                    raise
        raise CredentialRejected()  # unreachable; keeps the return type total


def table_path(table: str, *rest: str) -> tuple[str, ...]:
    return ("api", "now", "table", table, *rest)


def _safe(value: str) -> bool:
    return "^" not in value and value.isprintable()


def _stored(row: dict, name: str) -> str:
    return row[name]["value"]


def _display(row: dict, name: str, limit: int = 255) -> str | None:
    field = row.get(name)
    return text(field.get("display_value"), limit) if isinstance(field, dict) else None


def _updated_at(row: dict) -> datetime:
    return datetime.strptime(_stored(row, "sys_updated_on"), "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=UTC
    )


def _summary_fields(row: dict, record_type: RecordType, state: str | None = None) -> dict:
    # A caller that filtered on the stored choice value gets that value back, because the
    # governed service requires a returned state to equal the filter.
    if state is None or state != _stored(row, "state"):
        state = _display(row, "state")
    return {
        "record_id": _stored(row, "sys_id"),
        "number": _stored(row, "number"),
        "scope_id": record_type.value,
        "record_type": record_type,
        "short_description": _display(row, "short_description"),
        "state": state,
        "priority": _display(row, "priority"),
        "assignment_group": _display(row, "assignment_group"),
        "assignee_display": _display(row, "assigned_to"),
        "updated_at": _updated_at(row),
    }


def _write_result(row: dict, record_type: RecordType) -> ServiceNowWriteResult:
    return ServiceNowWriteResult(
        record_id=_stored(row, "sys_id"),
        number=_stored(row, "number"),
        scope_id=record_type.value,
        record_type=record_type,
        state=_display(row, "state"),
    )


def _result(body: Any) -> Any:
    if not isinstance(body, dict):
        raise ValueError("expected a result envelope")
    return body["result"]


class ServiceNowTableProvider:
    provider_id = "servicenow"

    def __init__(self, runtime: ConnectionRuntime, client_factory: ClientFactory) -> None:
        self._runtime = runtime
        self._http = ProviderHttp(client_factory)
        self._auth = ServiceNowAuth(self._http)

    def _connected(
        self,
        context: ServiceNowProviderContext,
        call: Callable[[ConnectionEndpoint, ConnectionSecret], T],
        *,
        write: bool = False,
    ) -> T:
        return use_connection(
            self._runtime,
            ResourceType.SERVICENOW,
            self.provider_id,
            context,
            write=write,
            call=call,
            failure=lambda kind: ServiceNowProviderFailure(_CODES[kind]),
        )

    def _use(
        self,
        context: ServiceNowProviderContext,
        call: Callable[[Upstream], T],
        *,
        write: bool = False,
    ) -> T:
        return self._connected(
            context,
            lambda endpoint, secret: self._auth.authorized(
                endpoint,
                secret,
                timeout=context.timeout_seconds,
                correlation_id=context.correlation_id,
                call=call,
            ),
            write=write,
        )

    @staticmethod
    def _params(record_type: RecordType) -> dict[str, str | int]:
        return {
            "sysparm_display_value": "all",
            "sysparm_exclude_reference_link": "true",
            "sysparm_fields": ",".join((*_FIELDS, TABLES[record_type][1])),
        }

    def _row(
        self,
        target: Upstream,
        method: str,
        record_type: RecordType,
        record_id: str | None,
        *,
        json_body: dict | None = None,
        display_input: bool = False,
    ) -> dict:
        params = self._params(record_type)
        if display_input:
            # Lets ``state`` be written with the same label reads return.
            params["sysparm_input_display_value"] = "true"
        path = table_path(TABLES[record_type][0], *((record_id,) if record_id else ()))
        row = _result(
            self._http.request(target, method, path, params=params, json_body=json_body).body
        )
        if not isinstance(row, dict):
            raise ValueError("expected one record")
        return row

    def get_record(
        self, context: ServiceNowProviderContext, request: GetServiceNowRecordRequest
    ) -> ServiceNowRecordDetail:
        def call(target: Upstream) -> ServiceNowRecordDetail:
            row = self._row(target, "GET", request.record_type, request.record_id)
            return ServiceNowRecordDetail(
                **_summary_fields(row, request.record_type),
                description=_display(row, "description", 10000),
                requester_display=_display(row, TABLES[request.record_type][1]),
            )

        return self._use(context, call)

    def search_records(
        self, context: ServiceNowProviderContext, request: SearchServiceNowRecordsRequest
    ) -> ServiceNowSearchPage:
        cursor = request.cursor or "0"
        if not (cursor.isascii() and cursor.isdigit()):
            raise ServiceNowProviderFailure(ServiceNowErrorCode.MALFORMED_UPSTREAM_RESPONSE)
        offset = int(cursor)
        filters = (request.number, request.state, request.text, request.assignment_group)
        if any(value is not None and not _safe(value) for value in filters):
            # Still checked by the runtime like any read, but nothing is sent.
            return self._connected(
                context, lambda endpoint, secret: ServiceNowSearchPage(records=(), has_more=False)
            )
        clauses = []
        if request.number is not None:
            clauses.append(f"number={request.number}")
        if request.state is not None:
            clauses.append(f"state={request.state}")
        if request.assignment_group is not None:
            clauses.append(f"assignment_group.name={request.assignment_group}")
        if request.text is not None:
            clauses.append(f"short_descriptionLIKE{request.text}^ORdescriptionLIKE{request.text}")
        params = {
            **self._params(request.record_type),
            "sysparm_query": "^".join((*clauses, "ORDERBYsys_id")),
            # One more than the page, to learn whether another page exists.
            "sysparm_limit": request.page_size + 1,
            "sysparm_offset": offset,
        }

        def call(target: Upstream) -> ServiceNowSearchPage:
            reply = self._http.request(
                target, "GET", table_path(TABLES[request.record_type][0]), params=params
            )
            rows = _result(reply.body)
            if not isinstance(rows, list):
                raise ValueError("expected a list of records")
            has_more = len(rows) > request.page_size
            page = rows[: request.page_size]
            return ServiceNowSearchPage(
                records=tuple(
                    ServiceNowRecordSummary(
                        **_summary_fields(row, request.record_type, request.state)
                    )
                    for row in page
                ),
                next_cursor=str(offset + len(page)) if has_more else None,
                has_more=has_more,
            )

        return self._use(context, call)

    def create_record(
        self, context: ServiceNowProviderContext, request: CreateServiceNowRecordRequest
    ) -> ServiceNowWriteResult:
        body = {"short_description": request.short_description}
        if request.description is not None:
            body["description"] = request.description

        def call(target: Upstream) -> ServiceNowWriteResult:
            row = self._row(target, "POST", request.record_type, None, json_body=body)
            return _write_result(row, request.record_type)

        return self._use(context, call, write=True)

    def update_record(
        self, context: ServiceNowProviderContext, request: UpdateServiceNowRecordRequest
    ) -> ServiceNowWriteResult:
        body = {
            name: value
            for name in ("short_description", "description", "state")
            if (value := getattr(request, name)) is not None
        }

        def call(target: Upstream) -> ServiceNowWriteResult:
            row = self._row(
                target,
                "PATCH",
                request.record_type,
                request.record_id,
                json_body=body,
                display_input="state" in body,
            )
            return _write_result(row, request.record_type)

        return self._use(context, call, write=True)

    def add_comment(
        self, context: ServiceNowProviderContext, request: AddServiceNowCommentRequest
    ) -> ServiceNowJournalResult:
        def call(target: Upstream) -> ServiceNowJournalResult:
            row = self._row(
                target,
                "PATCH",
                request.record_type,
                request.record_id,
                json_body={_JOURNAL_FIELDS[request.channel]: request.body},
            )
            # The Table API does not return the journal row, and reading sys_journal_field
            # needs an ACL integration users rarely have. The record's modification count
            # identifies this write instead.
            return ServiceNowJournalResult(
                record_id=_stored(row, "sys_id"),
                scope_id=request.record_type.value,
                record_type=request.record_type,
                channel=request.channel,
                entry_id=f"{_stored(row, 'sys_id')}.{_stored(row, 'sys_mod_count')}",
                created_at=_updated_at(row),
            )

        return self._use(context, call, write=True)
