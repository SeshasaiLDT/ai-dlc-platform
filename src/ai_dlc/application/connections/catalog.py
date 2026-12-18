"""The provider catalog: what kinds of connection exist and what each one needs.

A provider is data plus an optional live probe. Adding one (qTest, another database MCP
server) is a ``ProviderDescriptor`` registered on the catalog and, when it can be checked
live, a ``ConnectionProbe``; nothing else in the connection service changes. A provider's
settings are validated here, so a URL that is not HTTPS, carries a credential, or points at a
host this deployment has not approved never reaches storage or a network call.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from ai_dlc.application.resource_bindings.models import ResourceType
from ai_dlc.domain.initiative.enums import GitProvider

from .models import AccessMode, ConnectionKind
from .ports import ConnectionProbe

BOTH = (AccessMode.READ_ONLY, AccessMode.READ_WRITE)


class InvalidSettings(ValueError):
    """``field`` names the setting; the submitted value is never included."""

    def __init__(self, field: str):
        self.field = field
        super().__init__(f"invalid setting {field}")


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    label: str
    kind: Literal["text", "url"] = "text"
    required: bool = True
    default: str | None = None
    pattern: str = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"
    help: str = ""


@dataclass(frozen=True, slots=True)
class ProviderDescriptor:
    provider_id: str
    label: str
    kind: ConnectionKind
    # The Resource Binding type a binding of this connection has. None: not bindable yet.
    resource_type: ResourceType | None
    settings: tuple[FieldSpec, ...]
    # Alternative sets of fields the secret document must carry; any one complete set is enough.
    secret_fields: tuple[tuple[str, ...], ...]
    access_modes: tuple[AccessMode, ...] = BOTH
    # What an initiative selects through this connection.
    target_kind: Literal["repository", "project", "scope", "table"] = "repository"
    git_provider: GitProvider | None = None
    credential_help: str = ""
    # Where this provider's own service lives: exact hosts, or ".suffix" for its tenant
    # domains. A URL elsewhere (a self-hosted instance) needs the deployment's approval.
    hosts: tuple[str, ...] = ()


def _host_allowed(host: str, approved: tuple[str, ...], provider: tuple[str, ...]) -> bool:
    """The provider's own hosts, or a host (or subdomain of one) this deployment approved.

    Nothing is allowed by default: an unlisted host is refused, so a connection cannot be
    pointed at an arbitrary HTTPS server.
    """
    for item in provider:
        if item.startswith("."):
            # A tenant domain: exactly one label in front of the suffix.
            if host.endswith(item) and "." not in host[: -len(item)] and host != item[1:]:
                return True
        elif host == item:
            return True
    return any(host == item or host.endswith("." + item) for item in approved)


def validate_url(
    value: str, *, allowed_hosts: tuple[str, ...] = (), provider_hosts: tuple[str, ...] = ()
) -> str:
    """HTTPS, an approved DNS name, no credential, query or fragment. Returns it normalised."""
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or not host
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or len(value) > 300
        or re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", host)
        is None
        or host.endswith((".local", ".internal", ".localhost"))
        or not _host_allowed(host, allowed_hosts, provider_hosts)
    ):
        raise ValueError("unapproved url")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("unapproved url")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("unapproved url") from None
    if port not in (None, 443):
        raise ValueError("unapproved url")
    path = parts.path.rstrip("/")
    if re.fullmatch(r"(/[A-Za-z0-9._~-]+)*", path) is None or any(
        segment in (".", "..") for segment in path.split("/")
    ):
        raise ValueError("unapproved url")
    return f"https://{host}{path}"


class ConnectionCatalog:
    def __init__(self, *, allowed_hosts: Iterable[str] = ()) -> None:
        self._providers: dict[str, ProviderDescriptor] = {}
        self._probes: dict[str, ConnectionProbe] = {}
        self._allowed_hosts = tuple(sorted({item.lower().lstrip(".") for item in allowed_hosts}))

    def register(
        self, descriptor: ProviderDescriptor, probe: ConnectionProbe | None = None
    ) -> ConnectionCatalog:
        if descriptor.provider_id in self._providers:
            raise ValueError("provider already registered")
        if not descriptor.secret_fields or not all(descriptor.secret_fields):
            raise ValueError("a provider must name the secret fields it needs")
        self._providers[descriptor.provider_id] = descriptor
        if probe is not None:
            self._probes[descriptor.provider_id] = probe
        return self

    def attach_probe(self, provider_id: str, probe: ConnectionProbe) -> None:
        self.get(provider_id)
        self._probes[provider_id] = probe

    def get(self, provider_id: str) -> ProviderDescriptor:
        try:
            return self._providers[provider_id]
        except KeyError:
            raise KeyError("unknown provider") from None

    def find(self, provider_id: str) -> ProviderDescriptor | None:
        return self._providers.get(provider_id)

    def probe(self, provider_id: str) -> ConnectionProbe | None:
        return self._probes.get(provider_id)

    def list(self) -> tuple[ProviderDescriptor, ...]:
        return tuple(self._providers[key] for key in sorted(self._providers))

    def normalise(self, provider_id: str, settings: Mapping[str, str]) -> dict[str, str]:
        """The settings to store: every known field validated, nothing unknown kept."""
        descriptor = self.get(provider_id)
        known = {spec.name: spec for spec in descriptor.settings}
        unknown = sorted(set(settings) - set(known))
        if unknown:
            raise InvalidSettings(unknown[0])
        result: dict[str, str] = {}
        for spec in descriptor.settings:
            value = settings.get(spec.name)
            if value is None or value == "":
                value = spec.default
            if value is None:
                if spec.required:
                    raise InvalidSettings(spec.name)
                continue
            if not isinstance(value, str):
                raise InvalidSettings(spec.name)
            if spec.kind == "url":
                try:
                    value = validate_url(
                        value, allowed_hosts=self._allowed_hosts, provider_hosts=descriptor.hosts
                    )
                except ValueError:
                    raise InvalidSettings(spec.name) from None
            elif re.fullmatch(spec.pattern, value) is None:
                raise InvalidSettings(spec.name)
            result[spec.name] = value
        return result


_URL = "The HTTPS address of the provider's API. No credentials, query string or port."

GITHUB = ProviderDescriptor(
    provider_id="github",
    hosts=("api.github.com",),
    label="GitHub",
    kind=ConnectionKind.SOURCE_CONTROL,
    resource_type=ResourceType.GIT_REPOSITORY,
    settings=(
        FieldSpec("base_url", "API URL", "url", default="https://api.github.com", help=_URL),
        FieldSpec("owner", "Organization or user", help="Repositories are listed for this owner."),
    ),
    secret_fields=(("token",),),
    git_provider=GitProvider.GITHUB,
    credential_help=(
        "A fine-grained personal access token or GitHub App installation token, stored as "
        '{"token": "..."}. Read-only needs Metadata, Contents and Pull requests (read); '
        "read/write adds Contents and Pull requests (write)."
    ),
)
GITLAB = ProviderDescriptor(
    provider_id="gitlab",
    hosts=("gitlab.com",),
    label="GitLab",
    kind=ConnectionKind.SOURCE_CONTROL,
    resource_type=ResourceType.GIT_REPOSITORY,
    settings=(
        FieldSpec("base_url", "Instance URL", "url", default="https://gitlab.com", help=_URL),
        FieldSpec(
            "owner",
            "Group or namespace",
            pattern=r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}",
            help="Projects are listed for this top-level group.",
        ),
    ),
    secret_fields=(("token",),),
    git_provider=GitProvider.GITLAB,
    credential_help=(
        'A group or project access token, stored as {"token": "..."}. Read-only needs '
        "read_api and read_repository; read/write needs api and write_repository."
    ),
)
BITBUCKET = ProviderDescriptor(
    provider_id="bitbucket",
    hosts=("api.bitbucket.org",),
    label="Bitbucket Cloud",
    kind=ConnectionKind.SOURCE_CONTROL,
    resource_type=ResourceType.GIT_REPOSITORY,
    settings=(
        FieldSpec("base_url", "API URL", "url", default="https://api.bitbucket.org", help=_URL),
        FieldSpec("owner", "Workspace", help="Repositories are listed for this workspace."),
    ),
    secret_fields=(("token",), ("username", "password")),
    git_provider=GitProvider.BITBUCKET,
    credential_help=(
        'A workspace or repository access token, stored as {"token": "..."}, or an app '
        'password as {"username": "...", "password": "..."}. Read-only needs repository and '
        "pullrequest; read/write adds repository:write and pullrequest:write."
    ),
)
JIRA = ProviderDescriptor(
    provider_id="jira",
    hosts=(".atlassian.net",),
    label="Jira Cloud",
    kind=ConnectionKind.WORK_TRACKING,
    resource_type=ResourceType.JIRA,
    settings=(
        FieldSpec("base_url", "Site URL", "url", help="For example https://example.atlassian.net"),
    ),
    secret_fields=(("username", "token"),),
    target_kind="project",
    credential_help=(
        "The email address and API token of a service account, stored as "
        '{"username": "...", "token": "..."}. The account needs Browse projects; read/write '
        "adds Create issues, Edit issues, Transition issues and Add comments."
    ),
)
SERVICENOW = ProviderDescriptor(
    provider_id="servicenow",
    hosts=(".service-now.com",),
    label="ServiceNow",
    kind=ConnectionKind.SERVICE_MANAGEMENT,
    resource_type=ResourceType.SERVICENOW,
    settings=(
        FieldSpec(
            "base_url", "Instance URL", "url", help="For example https://example.service-now.com"
        ),
    ),
    secret_fields=(("username", "password"), ("client_id", "client_secret")),
    target_kind="scope",
    credential_help=(
        "An integration user, stored as "
        '{"username": "...", "password": "..."}, or an OAuth client-credentials application '
        'as {"client_id": "...", "client_secret": "..."}. Read-only needs the itil role or '
        "read ACLs on the bound tables; read/write adds write ACLs on them."
    ),
)
PGVECTOR = ProviderDescriptor(
    provider_id="pgvector",
    label="PostgreSQL (pgvector)",
    kind=ConnectionKind.KNOWLEDGE,
    resource_type=ResourceType.KNOWLEDGE,
    settings=(),
    secret_fields=(("username", "password", "host", "dbname"),),
    access_modes=(AccessMode.READ_ONLY,),
    target_kind="table",
    credential_help=(
        "A read-only database role, stored as "
        '{"username", "password", "host", "port", "dbname"} (the shape an RDS-managed secret '
        "has). The role needs SELECT on the knowledge tables and nothing else."
    ),
)


def default_catalog(*, allowed_hosts: Iterable[str] = ()) -> ConnectionCatalog:
    catalog = ConnectionCatalog(allowed_hosts=allowed_hosts)
    for descriptor in (GITHUB, GITLAB, BITBUCKET, JIRA, SERVICENOW, PGVECTOR):
        catalog.register(descriptor)
    return catalog
