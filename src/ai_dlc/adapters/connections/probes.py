"""Live checks for a connection: does the credential work here, and what can it be pointed at.

Trust boundary: a probe gets an endpoint and a credential from the connection service and
makes a few cheap authenticated reads against that endpoint only. It raises ``ProbeFailure``
with a code from ``models.ERROR_CODES``, or ``CredentialRejected`` for a 401, and never
anything carrying a URL, a header or response text. Names it returns come from the provider
and are data for a form, not instructions.
"""

from __future__ import annotations

from collections.abc import Callable

from ai_dlc.adapters.git_remote.bitbucket import authorization as bitbucket_authorization
from ai_dlc.adapters.servicenow.table_api import TABLES, ServiceNowAuth, table_path
from ai_dlc.application.connections.catalog import ConnectionCatalog
from ai_dlc.application.connections.ports import (
    ConnectionEndpoint,
    DiscoveredTarget,
    ProbeFailure,
)
from ai_dlc.application.secrets import ConnectionSecret, SecretError

from .http import (
    ClientFactory,
    FailureKind,
    HttpFailure,
    ProviderHttp,
    Upstream,
    basic,
    bearer,
    upstream,
)

_CODES = {
    FailureKind.FORBIDDEN: "permission_denied",
    FailureKind.NOT_FOUND: "endpoint_not_found",
    FailureKind.REJECTED: "unexpected_response",
    FailureKind.RATE_LIMITED: "rate_limited",
    FailureKind.UPSTREAM: "endpoint_unreachable",
    FailureKind.UNREACHABLE: "endpoint_unreachable",
    FailureKind.TIMEOUT: "endpoint_timeout",
    FailureKind.MALFORMED: "unexpected_response",
}
_MAX_TARGETS = 100
# Developer: the lowest GitLab role that can push branches and open merge requests.
_GITLAB_DEVELOPER = 30


def _probe[T](run: Callable[[], T]) -> T:
    """Reduce every outcome but a rejected credential to a ``ProbeFailure`` code."""
    code: str
    try:
        return run()
    except HttpFailure as exc:
        code = _CODES[exc.kind]
    except SecretError:
        code = "secret_missing_fields"
    except (ValueError, LookupError, TypeError, AttributeError):
        code = "unexpected_response"
    raise ProbeFailure(code)


def _limit(limit: int) -> int:
    return max(1, min(int(limit), _MAX_TARGETS))


def _matches(query: str | None, *names: object) -> bool:
    needle = (query or "").strip().casefold()
    return not needle or any(isinstance(name, str) and needle in name.casefold() for name in names)


def _or_not_found[T](first: Callable[[], T], second: Callable[[], T]) -> T:
    """``second`` when ``first`` is a 404: an owner is an organisation or a user."""
    try:
        return first()
    except HttpFailure as exc:
        if exc.kind is not FailureKind.NOT_FOUND:
            raise
    return second()


def _repository(owner: str, name: str, writable: bool | None) -> DiscoveredTarget:
    return DiscoveredTarget(
        id=f"{owner}/{name}",
        name=name,
        attributes={"owner": owner, "repository": name},
        writable=writable,
    )


class _Probe:
    def __init__(self, client_factory: ClientFactory) -> None:
        self._http = ProviderHttp(client_factory)


class GitHubProbe(_Probe):
    @staticmethod
    def _target(endpoint: ConnectionEndpoint, secret: ConnectionSecret, timeout: float) -> Upstream:
        return upstream(
            endpoint.base_url,
            {
                "Authorization": bearer(secret.reveal("token")),
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=timeout,
        )

    def validate(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, *, timeout: float
    ) -> None:
        def run() -> None:
            target = self._target(endpoint, secret, timeout)
            owner = endpoint.settings["owner"]
            _or_not_found(
                lambda: self._http.request(target, "GET", ("orgs", owner)),
                lambda: self._http.request(target, "GET", ("users", owner)),
            )

        _probe(run)

    def discover(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        *,
        query: str | None,
        limit: int,
        timeout: float,
    ) -> tuple[DiscoveredTarget, ...]:
        def run() -> tuple[DiscoveredTarget, ...]:
            target = self._target(endpoint, secret, timeout)
            owner = endpoint.settings["owner"]
            found: list[DiscoveredTarget] = []
            # The list endpoints cannot filter by name, so a few pages are filtered here.
            for page in (1, 2, 3):
                params = {"per_page": 100, "page": page, "sort": "full_name"}
                reply = _or_not_found(
                    lambda params=params: self._http.request(
                        target, "GET", ("orgs", owner, "repos"), params={**params, "type": "all"}
                    ),
                    lambda params=params: self._http.request(
                        target, "GET", ("users", owner, "repos"), params=params
                    ),
                )
                for item in reply.body:
                    if _matches(query, item["name"]):
                        push = (item.get("permissions") or {}).get("push")
                        found.append(
                            _repository(
                                item["owner"]["login"],
                                item["name"],
                                push if isinstance(push, bool) else None,
                            )
                        )
                if len(found) >= _limit(limit) or 'rel="next"' not in reply.headers.get("link", ""):
                    break
            return tuple(found[: _limit(limit)])

        return _probe(run)


class GitLabProbe(_Probe):
    @staticmethod
    def _target(endpoint: ConnectionEndpoint, secret: ConnectionSecret, timeout: float) -> Upstream:
        return upstream(
            endpoint.base_url + "/api/v4",
            {"Authorization": bearer(secret.reveal("token")), "Accept": "application/json"},
            timeout=timeout,
        )

    def validate(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, *, timeout: float
    ) -> None:
        def run() -> None:
            target = self._target(endpoint, secret, timeout)
            owner = endpoint.settings["owner"]

            def user() -> None:
                reply = self._http.request(target, "GET", ("users",), params={"username": owner})
                if not isinstance(reply.body, list) or not reply.body:
                    raise HttpFailure(FailureKind.NOT_FOUND)

            _or_not_found(
                lambda: self._http.request(
                    target, "GET", ("groups", owner), params={"with_projects": "false"}
                ),
                user,
            )

        _probe(run)

    def discover(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        *,
        query: str | None,
        limit: int,
        timeout: float,
    ) -> tuple[DiscoveredTarget, ...]:
        def run() -> tuple[DiscoveredTarget, ...]:
            target = self._target(endpoint, secret, timeout)
            owner = endpoint.settings["owner"]
            params: dict[str, str | int] = {"per_page": _limit(limit), "order_by": "path"}
            if query and query.strip():
                params["search"] = query.strip()
            reply = _or_not_found(
                lambda: self._http.request(
                    target, "GET", ("groups", owner, "projects"), params=params
                ),
                lambda: self._http.request(
                    target, "GET", ("users", owner, "projects"), params=params
                ),
            )
            found = []
            for item in reply.body:
                namespace = item["namespace"]["full_path"]
                # A binding names a project as owner/repository, so nested groups are left out.
                if "/" in namespace:
                    continue
                levels = [
                    access.get("access_level")
                    for access in (item.get("permissions") or {}).values()
                    if isinstance(access, dict)
                ]
                levels = [level for level in levels if isinstance(level, int)]
                found.append(
                    _repository(
                        namespace,
                        item["path"],
                        max(levels) >= _GITLAB_DEVELOPER if levels else None,
                    )
                )
            return tuple(found[: _limit(limit)])

        return _probe(run)


class BitbucketProbe(_Probe):
    @staticmethod
    def _target(endpoint: ConnectionEndpoint, secret: ConnectionSecret, timeout: float) -> Upstream:
        return upstream(
            endpoint.base_url + "/2.0",
            {"Authorization": bitbucket_authorization(secret), "Accept": "application/json"},
            timeout=timeout,
        )

    def validate(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, *, timeout: float
    ) -> None:
        def run() -> None:
            # Listing one repository is the read every binding of this workspace depends on,
            # and unlike /workspaces/{slug} it needs no account-level scope.
            self._http.request(
                self._target(endpoint, secret, timeout),
                "GET",
                ("repositories", endpoint.settings["owner"]),
                params={"pagelen": 1},
            )

        _probe(run)

    def discover(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        *,
        query: str | None,
        limit: int,
        timeout: float,
    ) -> tuple[DiscoveredTarget, ...]:
        def run() -> tuple[DiscoveredTarget, ...]:
            params: dict[str, str | int] = {"pagelen": _limit(limit), "sort": "slug"}
            if query and query.strip():
                literal = query.strip().replace("\\", "\\\\").replace('"', '\\"')
                params["q"] = f'name ~ "{literal}"'
            reply = self._http.request(
                self._target(endpoint, secret, timeout),
                "GET",
                ("repositories", endpoint.settings["owner"]),
                params=params,
            )
            # Bitbucket does not report the caller's permission on a listed repository.
            return tuple(
                _repository(item["workspace"]["slug"], item["slug"], None)
                for item in reply.body["values"]
            )[: _limit(limit)]

        return _probe(run)


class JiraProbe(_Probe):
    @staticmethod
    def _target(endpoint: ConnectionEndpoint, secret: ConnectionSecret, timeout: float) -> Upstream:
        return upstream(
            endpoint.base_url,
            {
                "Authorization": basic(secret.reveal("username"), secret.reveal("token")),
                "Accept": "application/json",
            },
            timeout=timeout,
        )

    def validate(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, *, timeout: float
    ) -> None:
        def run() -> None:
            reply = self._http.request(
                self._target(endpoint, secret, timeout), "GET", ("rest", "api", "3", "myself")
            )
            if not isinstance(reply.body["accountId"], str):
                raise ValueError("not an account")

        _probe(run)

    def discover(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        *,
        query: str | None,
        limit: int,
        timeout: float,
    ) -> tuple[DiscoveredTarget, ...]:
        def run() -> tuple[DiscoveredTarget, ...]:
            target = self._target(endpoint, secret, timeout)
            params: dict[str, str | int] = {"maxResults": _limit(limit), "orderBy": "key"}
            if query and query.strip():
                params["query"] = query.strip()

            def projects(action: str) -> list[dict]:
                reply = self._http.request(
                    target,
                    "GET",
                    ("rest", "api", "3", "project", "search"),
                    params={**params, "action": action},
                )
                return reply.body["values"]

            # ``action`` filters by the caller's permission: browse to see, create to write.
            creatable = {item["key"] for item in projects("create")}
            return tuple(
                DiscoveredTarget(
                    id=item["key"],
                    name=item["name"],
                    attributes={"project_key": item["key"]},
                    writable=item["key"] in creatable,
                )
                for item in projects("browse")
            )[: _limit(limit)]

        return _probe(run)


class ServiceNowProbe(_Probe):
    def __init__(self, client_factory: ClientFactory) -> None:
        super().__init__(client_factory)
        self._auth = ServiceNowAuth(self._http)

    def _readable(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, timeout: float
    ) -> list[DiscoveredTarget]:
        """The bound record types whose table answers a one-row read."""

        def call(target: Upstream) -> list[DiscoveredTarget]:
            found = []
            denied: HttpFailure | None = None
            for record_type, (table, _) in TABLES.items():
                try:
                    reply = self._http.request(
                        target,
                        "GET",
                        table_path(table),
                        params={"sysparm_limit": 1, "sysparm_fields": "sys_id"},
                    )
                except HttpFailure as exc:
                    if exc.kind is not FailureKind.FORBIDDEN:
                        raise
                    denied = exc
                    continue
                if not isinstance(reply.body["result"], list):
                    raise ValueError("expected a list of records")
                found.append(
                    DiscoveredTarget(
                        id=record_type.value,
                        name=record_type.value.replace("_", " ").title(),
                        attributes={"scope_id": record_type.value, "table": table},
                    )
                )
            if not found and denied is not None:
                raise HttpFailure(FailureKind.FORBIDDEN)
            return found

        return self._auth.authorized(
            endpoint, secret, timeout=timeout, correlation_id="", call=call
        )

    def validate(
        self, endpoint: ConnectionEndpoint, secret: ConnectionSecret, *, timeout: float
    ) -> None:
        _probe(lambda: self._readable(endpoint, secret, timeout))

    def discover(
        self,
        endpoint: ConnectionEndpoint,
        secret: ConnectionSecret,
        *,
        query: str | None,
        limit: int,
        timeout: float,
    ) -> tuple[DiscoveredTarget, ...]:
        found = _probe(lambda: self._readable(endpoint, secret, timeout))
        return tuple(item for item in found if _matches(query, item.id, item.name))[: _limit(limit)]


def attach_live_probes(catalog: ConnectionCatalog, client_factory: ClientFactory) -> None:
    for provider_id, probe in (
        ("github", GitHubProbe),
        ("gitlab", GitLabProbe),
        ("bitbucket", BitbucketProbe),
        ("jira", JiraProbe),
        ("servicenow", ServiceNowProbe),
    ):
        catalog.attach_probe(provider_id, probe(client_factory))
