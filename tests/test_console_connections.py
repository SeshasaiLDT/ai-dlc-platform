"""Connection administration: authorization, validation, persistence rules and audit."""

import asyncio
import json

import pytest
from support.connections import ENVIRONMENT, SECRETS
from support.console import ADMIN, ALPHA, BETA, BETA_ADMIN, OWNER, ROOT, STRANGER, A, ConsoleWorld
from support.operational import TABLE

from ai_dlc.adapters.connections.dynamodb import DynamoDbConnectionRepository
from ai_dlc.adapters.model_registry.dynamodb import DynamoDbModelRegistryRepository
from ai_dlc.adapters.orchestrator.operations import dispatch
from ai_dlc.adapters.resource_bindings.dynamodb import DynamoDbResourceBindingRepository
from ai_dlc.application.audit.trail import ListPlatformAuditEvents
from ai_dlc.application.connections.runtime import ConnectionRuntime, ConnectionUnavailable
from ai_dlc.application.console import connections as c
from ai_dlc.application.console.errors import ConsoleError
from ai_dlc.application.gateway.context import AuthenticatedRuntimeSelection
from ai_dlc.application.resource_bindings import LogicalResourceRef, ResourceType
from ai_dlc.application.resource_bindings.errors import BindingResolutionDeniedError
from ai_dlc.application.resource_bindings.models import ResourceAccess
from ai_dlc.application.workspace.ports import WorkspaceError


def durable(client) -> dict:
    """The stores a deployment uses, over the in-process DynamoDB double."""
    return dict(
        connections=DynamoDbConnectionRepository(client, TABLE),
        binding_repository=DynamoDbResourceBindingRepository(client, TABLE),
        model_repository=DynamoDbModelRegistryRepository(client, TABLE),
    )


@pytest.fixture(params=["memory", "dynamodb"])
def world(request):
    return ConsoleWorld(connection_stores=durable if request.param == "dynamodb" else None)


def code(call) -> str:
    with pytest.raises((ConsoleError, WorkspaceError)) as raised:
        call()
    return raised.value.code


def create(world, connection_id="acme-github", provider="github", *, by=ROOT, **overrides):
    parts = world.parts
    values = dict(
        connection_id=connection_id,
        provider_id=provider,
        display_name="Acme",
        settings={"owner": "trusted-owner"}
        if provider in {"github", "gitlab", "bitbucket"}
        else {"base_url": "https://example.atlassian.net"}
        if provider == "jira"
        else {"base_url": "https://example.service-now.com"}
        if provider == "servicenow"
        else {},
        secret_ref=parts.secret_name(provider, connection_id),
        access="read_only" if provider == "pgvector" else "read_write",
        initiatives=(ALPHA,),
    )
    values.update(overrides)
    return world.services.connections.create(c.CreateConnection(**values), by)


def ready(world, connection_id="acme-github", provider="github", **overrides):
    world.parts.put_secret(provider, connection_id)
    return create(world, connection_id, provider, **overrides)


def assign(world, connection_id="acme-github", resource="repo-one", *, by=ADMIN, **overrides):
    values = dict(
        initiative_id=ALPHA,
        connection_id=connection_id,
        logical_resource_id=resource,
        access="read_only",
        target={"owner": "trusted-owner", "repository": "trusted-repository"},
    )
    values.update(overrides)
    return world.services.connections.assign(c.AssignConnection(**values), by)


# -- who may do what ------------------------------------------------------------------------


def test_the_catalog_names_each_provider_and_where_its_secret_must_live(world):
    catalog = world.services.connections.catalog(c.Scope(), ROOT)
    providers = {item.provider_id: item for item in catalog.providers}
    assert set(providers) == {"github", "gitlab", "bitbucket", "jira", "servicenow", "pgvector"}
    github = providers["github"]
    assert github.secret_ref_template == (
        f"aidlc/{ENVIRONMENT}/connections/git-repository/{{connection_id}}"
    )
    assert github.secret_fields == (("token",),) and github.testable
    assert providers["pgvector"].access_modes == ("read_only",)
    # An initiative administrator reads it for their initiative; nobody else does.
    world.services.connections.catalog(c.Scope(initiative_id=ALPHA), ADMIN)
    assert code(lambda: world.services.connections.catalog(c.Scope(), ADMIN)) == (
        "authorization_failed"
    )


@pytest.mark.parametrize("principal", [ADMIN, OWNER, STRANGER, BETA_ADMIN])
def test_only_a_platform_administrator_changes_connections(world, principal):
    world.parts.put_secret("github", "acme-github")
    assert code(lambda: create(world, by=principal)) == "authorization_failed"
    created = create(world)
    connections = world.services.connections
    for call in (
        lambda: connections.update(
            c.UpdateConnection(
                connection_id="acme-github",
                display_name="x",
                settings={"owner": "trusted-owner"},
                access="read_only",
                initiatives=(),
                expected_revision=created.revision,
            ),
            principal,
        ),
        lambda: connections.set_status(
            c.SetConnectionStatus(
                connection_id="acme-github", enabled=False, expected_revision=created.revision
            ),
            principal,
        ),
        lambda: connections.rotate(c.RotateConnection(connection_id="acme-github"), principal),
    ):
        assert code(call) == "authorization_failed"
    assert world.parts.connections.find("acme-github").revision == created.revision


def test_an_initiative_administrator_sees_only_connections_offered_to_their_initiative(world):
    ready(world, "acme-github", initiatives=(ALPHA, BETA))
    ready(world, "beta-github", initiatives=(BETA,))
    connections = world.services.connections
    seen = connections.list(c.Scope(initiative_id=ALPHA), ADMIN).items
    assert [item.connection_id for item in seen] == ["acme-github"]
    # Other initiatives the connection is offered to are not disclosed.
    assert seen[0].initiatives == (ALPHA,)
    assert [i.connection_id for i in connections.list(c.Scope(), ROOT).items] == [
        "acme-github",
        "beta-github",
    ]
    for call in (
        lambda: connections.get(
            c.ConnectionRef(connection_id="beta-github", initiative_id=ALPHA), ADMIN
        ),
        lambda: connections.test(
            c.ConnectionRef(connection_id="beta-github", initiative_id=ALPHA), ADMIN
        ),
        lambda: connections.targets(
            c.ListTargets(connection_id="beta-github", initiative_id=ALPHA), ADMIN
        ),
        lambda: assign(world, "beta-github"),
    ):
        assert code(call) == "connection_not_found"
    # Naming another initiative does not help: membership there is required.
    assert code(lambda: connections.list(c.Scope(initiative_id=BETA), ADMIN)) == (
        "authorization_failed"
    )
    assert code(lambda: connections.list(c.Scope(initiative_id=ALPHA), OWNER)) == (
        "authorization_failed"
    )


def test_access_reports_connection_management_and_platform_administration(world):
    access = world.services.access
    admin = access.get(c.AssignmentScope(initiative_id=ALPHA), ADMIN)
    assert admin.can_manage_connections and not admin.platform_admin
    owner = access.get(c.AssignmentScope(initiative_id=ALPHA), OWNER)
    assert not owner.can_manage_connections
    from ai_dlc.application.console.access import PlatformAccessRequest

    assert access.platform(PlatformAccessRequest(), ROOT).platform_admin
    assert not access.platform(PlatformAccessRequest(), ADMIN).platform_admin


# -- what may be stored ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"provider_id": "subversion"}, "invalid_provider"),
        ({"settings": {"owner": "o", "base_url": "http://api.github.com"}}, "invalid_settings"),
        (
            {"settings": {"owner": "o", "base_url": "https://u:p@api.github.com"}},
            "invalid_settings",
        ),
        ({"settings": {"owner": "o", "base_url": "https://10.0.0.8"}}, "invalid_settings"),
        ({"settings": {"owner": "o", "base_url": "https://localhost"}}, "invalid_settings"),
        (
            {"settings": {"owner": "o", "base_url": "https://api.github.com:8443"}},
            "invalid_settings",
        ),
        (
            {"settings": {"owner": "o", "base_url": "https://api.github.com/?x=1"}},
            "invalid_settings",
        ),
        ({"settings": {"owner": "o", "token": "ghp-inline"}}, "invalid_settings"),
        ({"settings": {}}, "invalid_settings"),
        ({"initiatives": ("no-such-initiative",)}, "invalid_initiative"),
        (
            {"secret_ref": "aidlc/production/connections/git-repository/acme-github"},
            "invalid_secret_ref",
        ),
        ({"secret_ref": "aidlc/runtime/connections/git-repository/another"}, "invalid_secret_ref"),
        ({"secret_ref": "aidlc/runtime/connections/jira/acme-github"}, "invalid_secret_ref"),
        (
            {"secret_ref": "arn:aws:secretsmanager:us-east-1:123456789012:secret:x"},
            "invalid_secret_ref",
        ),
    ],
)
def test_a_connection_that_is_not_safe_to_store_is_refused(world, overrides, expected):
    assert code(lambda: create(world, **overrides)) == expected
    assert world.parts.connections.list_all() == ()


def test_a_knowledge_connection_cannot_be_read_write(world):
    assert code(lambda: create(world, "kb", "pgvector", access="read_write")) == "invalid_access"


def test_an_approved_host_list_limits_where_a_connection_may_point():
    from ai_dlc.application.connections.catalog import InvalidSettings, default_catalog

    catalog = default_catalog(allowed_hosts=("atlassian.net", "api.github.com"))
    assert catalog.normalise("jira", {"base_url": "https://acme.atlassian.net/"}) == {
        "base_url": "https://acme.atlassian.net"
    }
    for url in ("https://evil.example.com", "https://atlassian.net.evil.example.com"):
        with pytest.raises(InvalidSettings):
            catalog.normalise("jira", {"base_url": url})


def test_a_connection_id_is_taken_once_and_nothing_stored_is_a_credential(world):
    view = ready(world)
    assert view.audit_recorded is True and view.health == "unknown" and view.revision == 1
    assert code(lambda: create(world)) == "connection_exists"
    stored = world.parts.connections.find("acme-github").model_dump_json()
    for text in (stored, view.model_dump_json()):
        assert SECRETS["github"]["token"] not in text
    assert view.settings == {"base_url": "https://api.github.com", "owner": "trusted-owner"}


# -- validation, health and rotation ----------------------------------------------------------


def test_a_passing_check_marks_the_connection_healthy(world):
    ready(world)
    ref = c.ConnectionRef(connection_id="acme-github", initiative_id=ALPHA)
    view = world.services.connections.test(ref, ADMIN)
    assert (view.health, view.last_error, view.secret_version) == ("healthy", None, "v1")
    assert view.last_validated_at is not None and view.revision == 2
    assert view.secret_rotated_at is None


def test_each_failed_check_is_a_result_with_a_fixed_code(world):
    connections, parts = world.services.connections, world.parts
    create(world)  # no secret yet
    ref = c.ConnectionRef(connection_id="acme-github")
    assert connections.test(ref, ROOT).last_error == "secret_not_found"
    parts.secret_store.rotate(parts.secret_name("github", "acme-github"), {"username": "only"})
    assert connections.test(ref, ROOT).last_error == "secret_missing_fields"
    parts.put_secret("github", "acme-github")
    parts.secret_store.denied.add(parts.secret_name("github", "acme-github"))
    assert connections.test(ref, ROOT).last_error == "secret_access_denied"
    parts.secret_store.denied.clear()
    parts.secret_store.unavailable = True
    assert connections.test(ref, ROOT).last_error == "secret_unavailable"
    parts.secret_store.unavailable = False
    for failure in ("permission_denied", "endpoint_unreachable", "rate_limited"):
        parts.probes["github"].failure = failure
        view = connections.test(ref, ROOT)
        assert (view.health, view.last_error) == ("unhealthy", failure)
    parts.probes["github"].failure = "credential_rejected"
    assert connections.test(ref, ROOT).last_error == "credential_rejected"
    parts.probes["github"].failure = None
    assert connections.test(ref, ROOT).health == "healthy"


def test_provider_text_never_reaches_a_stored_record_a_response_or_the_audit_trail(world):
    ready(world)
    leak = "401 Bad credentials for token ghp-not-a-real-token at https://api.github.com"
    for raised in (RuntimeError(leak), __import__("builtins").ValueError(leak)):
        world.parts.probes["github"].raises = raised
        view = world.services.connections.test(c.ConnectionRef(connection_id="acme-github"), ROOT)
        assert view.last_error == "unexpected_response"
    from ai_dlc.application.connections.ports import ProbeFailure

    world.parts.probes["github"].raises = ProbeFailure(leak)
    view = world.services.connections.test(c.ConnectionRef(connection_id="acme-github"), ROOT)
    assert view.last_error == "unexpected_response"
    assert (
        code(
            lambda: world.services.connections.targets(
                c.ListTargets(connection_id="acme-github"), ROOT
            )
        )
        == "connection_test_failed"
    )
    trail = world.audit_store.list_target(None, "connection", "acme-github", limit=50, cursor=None)
    everything = (
        view.model_dump_json()
        + world.parts.connections.find("acme-github").model_dump_json()
        + json.dumps([e.model_dump(mode="json") for e in trail.items])
    )
    assert "ghp-" not in everything and "Bad credentials" not in everything


def test_a_secret_limited_to_other_initiatives_fails_validation(world):
    world.parts.put_secret(
        "github", "acme-github", {**SECRETS["github"], "allowed_initiatives": [BETA]}
    )
    create(world, initiatives=(ALPHA,))
    view = world.services.connections.test(c.ConnectionRef(connection_id="acme-github"), ROOT)
    assert view.last_error == "secret_initiatives_not_allowed"
    assert world.parts.probes["github"].calls == []


def test_rotation_rereads_the_secret_records_the_new_version_and_revalidates(world):
    connections, parts = world.services.connections, world.parts
    ready(world)
    ref = c.ConnectionRef(connection_id="acme-github")
    connections.test(ref, ROOT)
    # The provider starts refusing the old credential; nothing was rotated yet.
    parts.probes["github"].rejected_versions.add("v1")
    assert connections.test(ref, ROOT).last_error == "credential_rejected"
    parts.put_secret("github", "acme-github", {**SECRETS["github"], "token": "ghp-second-not-real"})
    view = connections.rotate(c.RotateConnection(connection_id="acme-github"), ROOT)
    assert (view.health, view.secret_version) == ("healthy", "v2")
    assert view.secret_rotated_at is not None and view.audit_recorded is True
    actions = [a for a, _ in world.audit_actions("connection", "acme-github", None)]
    assert {"connection.rotation_requested", "connection.rotated"} <= set(actions)


def test_a_check_that_meets_a_rotated_credential_retries_once_with_the_new_one():
    world = ConsoleWorld()
    parts = world.parts
    # A cache that outlives the rotation, as a deployment has.
    from ai_dlc.application.secrets import ConnectionSecrets

    cached = ConnectionSecrets(parts.secret_store, environment=ENVIRONMENT, ttl_seconds=300)
    parts.checker._secrets = cached
    ready(world)
    ref = c.ConnectionRef(connection_id="acme-github")
    assert world.services.connections.test(ref, ROOT).secret_version == "v1"
    parts.put_secret("github", "acme-github", {**SECRETS["github"], "token": "ghp-second-not-real"})
    parts.probes["github"].rejected_versions.add("v1")
    parts.probes["github"].calls.clear()
    view = world.services.connections.test(ref, ROOT)
    assert (view.health, view.secret_version) == ("healthy", "v2")
    assert [version for _, _, version in parts.probes["github"].calls] == ["v1", "v2"]
    assert view.secret_rotated_at is not None


# -- editing --------------------------------------------------------------------------------


def update(world, view, **overrides):
    values = dict(
        connection_id=view.connection_id,
        display_name=view.display_name,
        settings=view.settings,
        access=view.access,
        initiatives=view.initiatives,
        expected_revision=view.revision,
    )
    values.update(overrides)
    return world.services.connections.update(c.UpdateConnection(**values), ROOT)


def test_an_edit_made_from_a_stale_view_is_refused_and_changes_nothing(world):
    first = ready(world)
    second = update(world, first, display_name="Renamed")
    assert (second.display_name, second.revision) == ("Renamed", 2)
    assert code(lambda: update(world, first, display_name="Lost update")) == "stale_connection"
    assert world.parts.connections.find("acme-github").display_name == "Renamed"
    assert (
        code(
            lambda: world.services.connections.set_status(
                c.SetConnectionStatus(
                    connection_id="acme-github", enabled=False, expected_revision=1
                ),
                ROOT,
            )
        )
        == "stale_connection"
    )


def test_moving_a_connection_to_another_endpoint_forgets_its_health(world):
    ready(world)
    view = world.services.connections.test(c.ConnectionRef(connection_id="acme-github"), ROOT)
    kept = update(world, view, display_name="Same endpoint")
    assert kept.health == "healthy"
    moved = update(world, kept, settings={"owner": "another-owner"})
    assert (moved.health, moved.last_error) == ("unknown", None)


def test_a_connection_in_use_cannot_be_withdrawn_or_downgraded_but_can_be_stopped(world):
    view = ready(world)
    assign(world, access="read_write")
    assert code(lambda: update(world, view, initiatives=())) == "connection_in_use"
    assert code(lambda: update(world, view, access="read_only")) == "connection_in_use"
    stopped = world.services.connections.set_status(
        c.SetConnectionStatus(
            connection_id="acme-github", enabled=False, expected_revision=view.revision
        ),
        ROOT,
    )
    assert stopped.status == "disabled"
    assert code(lambda: assign(world, expected_revision=1)) == "connection_disabled"
    assert (
        code(
            lambda: world.services.connections.targets(
                c.ListTargets(connection_id="acme-github"), ROOT
            )
        )
        == "connection_disabled"
    )


# -- assignments ------------------------------------------------------------------------------


def test_assignments_list_what_the_profile_declares_and_the_retrieval_options(world):
    listing = world.services.connections.assignments(c.AssignmentScope(initiative_id=ALPHA), ADMIN)
    slots = {(s.resource_type, s.logical_resource_id): s for s in listing.slots}
    assert set(slots) == {
        ("git_repository", "repo-one"),
        ("jira", "jira"),
        ("knowledge", "architecture"),
        ("knowledge", "codebase"),
    }
    assert slots[("git_repository", "repo-one")].write_allowed
    assert not slots[("knowledge", "architecture")].write_allowed
    assert listing.items == () and listing.retrieval.mode == "hybrid"
    assert (
        code(
            lambda: world.services.connections.assignments(
                c.AssignmentScope(initiative_id=ALPHA), OWNER
            )
        )
        == "authorization_failed"
    )
    assert (
        code(
            lambda: world.services.connections.assignments(
                c.AssignmentScope(initiative_id=ALPHA), BETA_ADMIN
            )
        )
        == "authorization_failed"
    )


def test_assigning_a_repository_writes_a_binding_the_governed_path_resolves(world):
    ready(world)
    targets = world.services.connections.targets(
        c.ListTargets(connection_id="acme-github", initiative_id=ALPHA, query="trusted-rep"), ADMIN
    )
    assert [t.attributes for t in targets.items] == [
        {"owner": "trusted-owner", "repository": "trusted-repository"}
    ]
    view = assign(world)
    assert (view.status, view.access, view.revision) == ("active", "read_only", 1)
    assert view.provider_id == "github" and view.audit_recorded is True
    listing = world.services.connections.assignments(c.AssignmentScope(initiative_id=ALPHA), ADMIN)
    assert [i.logical_resource_id for i in listing.items] == ["repo-one"]

    trusted = world.contexts.resolve(
        AuthenticatedRuntimeSelection(OWNER, ALPHA, ENVIRONMENT, "corr-1")
    )
    reference = LogicalResourceRef(ResourceType.GIT_REPOSITORY, "repo-one")
    resolved = world.parts.bindings.resolve(
        reference, context=trusted.resolution, access=ResourceAccess.READ
    )
    assert resolved.binding.details.connection_alias == "acme-github"
    # Read-only is a ceiling: the developer's own write permission does not lift it.
    with pytest.raises(BindingResolutionDeniedError):
        world.parts.bindings.resolve(
            reference, context=trusted.resolution, access=ResourceAccess.WRITE
        )
    upgraded = assign(world, access="read_write", expected_revision=view.revision)
    assert (upgraded.access, upgraded.revision) == ("read_write", 2)
    world.parts.bindings.resolve(reference, context=trusted.resolution, access=ResourceAccess.WRITE)


def test_read_write_needs_a_read_write_connection_and_a_profile_that_enables_writes():
    document = A.model_dump(mode="json")
    document["policies"]["git_write"]["enabled"] = False
    from ai_dlc.domain.initiative import InitiativeProfile

    world = ConsoleWorld(profiles=(InitiativeProfile.model_validate(document),))
    ready(world)
    assert code(lambda: assign(world, access="read_write")) == "write_policy_disabled"
    world = ConsoleWorld()
    ready(world, access="read_only")
    assert code(lambda: assign(world, access="read_write")) == "connection_read_only"
    assert world.parts.bindings.list(environment=ENVIRONMENT, initiative_id=ALPHA) == ()


def test_an_assignment_must_fit_the_profile_the_provider_and_the_connection(world):
    ready(world)
    ready(world, "acme-gitlab", "gitlab")
    ready(world, "not-offered", initiatives=())
    assert code(lambda: assign(world, resource="unknown-repo")) == "unknown_resource"
    assert code(lambda: assign(world, "acme-gitlab")) == "provider_mismatch"
    assert code(lambda: assign(world, "not-offered", by=ROOT)) == "connection_not_assigned"
    assert code(lambda: assign(world, target={"owner": "../etc", "repository": "x y"})) == (
        "invalid_target"
    )
    assert code(lambda: assign(world, "missing")) == "connection_not_found"


def test_assignment_changes_are_conditional_and_can_be_removed(world):
    ready(world)
    first = assign(world)
    assert code(lambda: assign(world)) == "stale_assignment"  # already exists
    second = assign(world, expected_revision=first.revision, by=ROOT)
    assert code(lambda: assign(world, expected_revision=first.revision)) == "stale_assignment"
    unassign = c.UnassignConnection(
        initiative_id=ALPHA,
        resource_type="git_repository",
        logical_resource_id="repo-one",
        expected_revision=first.revision,
    )
    assert code(lambda: world.services.connections.unassign(unassign, ADMIN)) == "stale_assignment"
    removed = world.services.connections.unassign(
        unassign.model_copy(update={"expected_revision": second.revision}), ADMIN
    )
    assert removed.status == "disabled"
    assert code(lambda: world.services.connections.unassign(unassign, OWNER)) == (
        "authorization_failed"
    )
    again = assign(world, expected_revision=removed.revision)
    assert again.status == "active"


def test_jira_and_several_knowledge_sources_can_each_be_bound(world):
    ready(world, "acme-jira", "jira")
    ready(world, "kb-main", "pgvector")
    ready(world, "kb-runbooks", "pgvector")
    jira = assign(world, "acme-jira", "jira", target={})
    assert (jira.resource_type, jira.target) == ("jira", {})
    first = assign(
        world,
        "kb-main",
        "architecture",
        target={
            "table": "knowledge_chunks",
            "namespace": "public",
            "isolation": "filtered_shared_location",
        },
    )
    second = assign(
        world,
        "kb-runbooks",
        "codebase",
        target={"table": "runbook_chunks", "namespace": None, "isolation": "separate_location"},
    )
    assert first.target["isolation"] == "filtered_shared_location"
    assert second.target == {
        "table": "runbook_chunks",
        "namespace": None,
        "isolation": "separate_location",
    }
    bindings = world.parts.bindings.list(environment=ENVIRONMENT, initiative_id=ALPHA)
    knowledge = [b for b in bindings if b.key.resource_type is ResourceType.KNOWLEDGE]
    assert len(knowledge) == 2
    shared = next(b for b in knowledge if b.key.logical_resource_id == "architecture")
    # The server adds the mandatory initiative filter itself.
    assert [(f.field, f.value) for f in shared.details.mandatory_filters] == [
        ("initiative_id", ALPHA)
    ]
    assert (
        code(
            lambda: assign(
                world, "kb-main", "codebase", target={"table": "x; drop", "isolation": "x"}
            )
        )
        == "invalid_target"
    )
    assert code(lambda: assign(world, "kb-main", "architecture", access="read_write")) == (
        "connection_read_only"
    )


def test_two_initiatives_cannot_share_one_knowledge_location_without_filtering(world):
    ready(world, "kb-main", "pgvector", initiatives=(ALPHA, BETA))
    target = {"table": "knowledge_chunks", "namespace": "public", "isolation": "separate_location"}
    assign(world, "kb-main", "architecture", target=target)
    assert (
        code(
            lambda: assign(
                world, "kb-main", "architecture", by=BETA_ADMIN, initiative_id=BETA, target=target
            )
        )
        == "binding_isolation_conflict"
    )


# -- runtime --------------------------------------------------------------------------------


def test_the_runtime_gives_an_adapter_a_credential_only_for_an_allowed_call(world):
    parts = world.parts
    ready(world, access="read_only")
    ready(world, "acme-jira", "jira")
    runtime = ConnectionRuntime(parts.connections, parts.secrets, parts.catalog)
    # A connection that has never been tested is not used at all.
    with pytest.raises(ConnectionUnavailable) as untested:
        runtime.use(
            ResourceType.GIT_REPOSITORY,
            "acme-github",
            initiative_id=ALPHA,
            write=False,
            call=lambda endpoint, secret: "sent",
        )
    assert untested.value.code == "connection_unvalidated"
    for connection_id in ("acme-github", "acme-jira"):
        tested = world.services.connections.test(c.ConnectionRef(connection_id=connection_id), ROOT)
        assert tested.health == "healthy" and tested.validation_required is False
    seen = []

    def call(endpoint, secret):
        seen.append((endpoint.base_url, secret.has("token")))
        return "ok"

    git = ResourceType.GIT_REPOSITORY
    assert runtime.use(git, "acme-github", initiative_id=ALPHA, write=False, call=call) == "ok"
    assert seen == [("https://api.github.com", True)]
    reads = len(parts.secret_store.reads)
    for alias, kind, initiative, write, expected in (
        ("acme-github", git, ALPHA, True, "connection_read_only"),
        ("acme-github", git, BETA, False, "connection_not_assigned"),
        ("acme-jira", git, ALPHA, False, "connection_type_mismatch"),
        ("missing", git, ALPHA, False, "connection_not_found"),
    ):
        with pytest.raises(ConnectionUnavailable) as raised:
            runtime.use(kind, alias, initiative_id=initiative, write=write, call=call)
        assert raised.value.code == expected
    view = world.services.connections.get(c.ConnectionRef(connection_id="acme-github"), ROOT)
    world.services.connections.set_status(
        c.SetConnectionStatus(
            connection_id="acme-github", enabled=False, expected_revision=view.revision
        ),
        ROOT,
    )
    with pytest.raises(ConnectionUnavailable) as raised:
        runtime.use(git, "acme-github", initiative_id=ALPHA, write=False, call=call)
    assert raised.value.code == "connection_disabled"
    # None of the refusals read a secret or reached the adapter.
    assert len(parts.secret_store.reads) == reads and len(seen) == 1


# -- audit ------------------------------------------------------------------------------------


def test_every_change_is_on_the_trail_with_its_actor(world):
    view = ready(world)
    world.services.connections.test(c.ConnectionRef(connection_id="acme-github"), ROOT)
    assign(world)
    connection = world.audit_actions("connection", "acme-github", None)
    assert ("connection.created", ROOT.subject_id) in connection
    assert ("connection.create_requested", ROOT.subject_id) in connection
    assert ("connection.validated", ROOT.subject_id) in connection
    binding = world.audit_actions("resource_binding", "git_repository:repo-one", ALPHA)
    assert ("connection.assigned", ADMIN.subject_id) in binding
    assert ("configuration.binding.created", "resource_bindings") in binding
    assert view.audit_recorded is True

    page = world.services.platform_audit.list(
        ListPlatformAuditEvents(target_type="connection", target_id="acme-github"), ROOT
    )
    assert {e.action for e in page.items} >= {"connection.created", "connection.validated"}
    assert (
        code(lambda: world.services.platform_audit.list(ListPlatformAuditEvents(), ADMIN))
        == "authorization_failed"
    )


def test_nothing_changes_when_the_change_cannot_be_audited_first(world):
    world.parts.put_secret("github", "acme-github")
    original = world.audit_store.append

    def failing(event):
        raise RuntimeError("audit store down")

    world.audit_store.append = failing
    assert code(lambda: create(world)) == "audit_unavailable"
    assert world.parts.connections.list_all() == ()
    world.audit_store.append = original
    create(world)
    world.audit_store.append = failing
    assert code(lambda: assign(world)) == "audit_unavailable"
    assert world.parts.bindings.list(environment=ENVIRONMENT, initiative_id=ALPHA) == ()


def test_a_change_whose_outcome_cannot_be_audited_says_so(world):
    world.parts.put_secret("github", "acme-github")
    original, calls = world.audit_store.append, []

    def second_fails(event):
        calls.append(event.action)
        if len(calls) > 1:
            raise RuntimeError("audit store down")
        original(event)

    world.audit_store.append = second_fails
    view = create(world)
    assert view.audit_recorded is False
    assert world.parts.connections.find("acme-github") is not None


# -- over the host ----------------------------------------------------------------------------


class Host:
    def __init__(self, services):
        self.connections, self.access = services.connections, services.access
        self.models, self.platform_audit = services.models, services.platform_audit


async def call(world, operation, request, principal):
    return await dispatch(
        Host(world.services), {"operation": operation, "request": request}, principal
    )


def test_operations_map_refusals_to_statuses(world):
    asyncio.run(_operations(world))


async def _operations(world):
    world.parts.put_secret("github", "acme-github")
    body = {
        "connection_id": "acme-github",
        "provider_id": "github",
        "display_name": "Acme",
        "settings": {"owner": "trusted-owner"},
        "secret_ref": world.parts.secret_name("github", "acme-github"),
        "access": "read_only",
        "initiatives": [ALPHA],
    }
    assert (await call(world, "connection.create", body, ADMIN))[0] == 403
    status, created = await call(world, "connection.create", body, ROOT)
    assert status == 200 and created["revision"] == 1
    assert (await call(world, "connection.create", body, ROOT)) == (
        409,
        {"error": "connection_exists"},
    )
    assert (await call(world, "connection.create", {**body, "token": "x"}, ROOT))[0] == 400
    assert (await call(world, "connection.get", {"connection_id": "nope"}, ROOT))[0] == 404
    assert (
        await call(
            world,
            "connection.create",
            {**body, "connection_id": "other", "secret_ref": "elsewhere"},
            ROOT,
        )
    ) == (400, {"error": "invalid_secret_ref"})
    status, tested = await call(world, "connection.test", {"connection_id": "acme-github"}, ROOT)
    assert status == 200 and tested["health"] == "healthy"
    assert (await call(world, "platform.access", {}, ROOT)) == (200, {"platform_admin": True})
    status, page = await call(
        world, "audit.platform", {"target_type": "connection", "target_id": "acme-github"}, ROOT
    )
    assert status == 200 and page["items"]
    assert (await call(world, "connection.list", {}, OWNER))[0] == 403


# -- durable stores ---------------------------------------------------------------------------


def test_a_second_runtime_sees_and_enforces_what_the_first_one_stored():
    world = ConsoleWorld(connection_stores=durable)
    ready(world)
    assign(world)
    other = durable(world.client)
    stored = other["connections"].find("acme-github")
    assert stored.revision == 1 and stored.initiatives == frozenset({ALPHA})
    (binding,) = other["binding_repository"].list_all()
    assert binding == world.parts.binding_repository.find(binding.key)
    assert binding.access is ResourceAccess.READ
    # A stale writer in the other runtime loses, and the stored record is untouched.
    from ai_dlc.application.connections.models import ConnectionConflict

    newer = stored.model_copy(update={"revision": 2, "display_name": "First"})
    other["connections"].replace(newer, expected_revision=1)
    with pytest.raises(ConnectionConflict):
        world.parts.connections.replace(
            stored.model_copy(update={"revision": 2, "display_name": "Second"}),
            expected_revision=1,
        )
    assert world.parts.connections.find("acme-github").display_name == "First"
    items = [
        item
        for table in world.client._tables.values()
        for item in table["items"].values()
        if item["entity"]["S"] in {"connection", "resource_binding", "resource_binding_guard"}
    ]
    assert items and all(item["pk"]["S"].startswith("PLATFORM#") for item in items)


def test_concurrent_binding_writes_cannot_both_pass_the_isolation_rules():
    world = ConsoleWorld(connection_stores=durable)
    ready(world, "kb-main", "pgvector", initiatives=(ALPHA, BETA))
    target = {"table": "knowledge_chunks", "namespace": "public", "isolation": "separate_location"}
    repository = world.parts.binding_repository
    original, raced = repository._table.transact, []

    def beta_writes_first(operations):
        # Between this writer's read and its write, the other initiative claims the location.
        if not raced:
            raced.append(True)
            assign(
                world, "kb-main", "architecture", by=BETA_ADMIN, initiative_id=BETA, target=target
            )
        return original(operations)

    repository._table.transact = beta_writes_first
    assert code(lambda: assign(world, "kb-main", "architecture", target=target)) == (
        "binding_isolation_conflict"
    )
    repository._table.transact = original
    bound = world.parts.bindings.list(environment=ENVIRONMENT, initiative_id=BETA)
    assert [b.key.logical_resource_id for b in bound] == ["architecture"]
    assert world.parts.bindings.list(environment=ENVIRONMENT, initiative_id=ALPHA) == ()


# -- a validation result belongs to the revision it tested ---------------------------------------


def _during_check(world, act):
    world.parts.probes["github"].during = act


def stored(world, connection_id="acme-github"):
    return world.parts.connections.find(connection_id)


@pytest.fixture
def hosted(world):
    """Two approved hosts and a secret valid for both, so an edit can move between them."""
    world.parts.catalog._allowed_hosts = ("github.corp.example",)
    world.parts.put_secret(
        "github",
        "acme-github",
        {**SECRETS["github"], "allowed_hosts": ["api.github.com", "github.corp.example"]},
    )
    create(world)
    return world


def test_a_result_for_an_endpoint_that_was_changed_mid_check_is_discarded(hosted):
    world, connections = hosted, hosted.services.connections
    ref = c.ConnectionRef(connection_id="acme-github")
    tested = connections.get(ref, ROOT)
    _during_check(
        world,
        lambda: update(
            world,
            tested,
            settings={**tested.settings, "base_url": "https://github.corp.example/api/v3"},
        ),
    )
    # The probe "succeeds" against api.github.com while the record moves to another host.
    assert code(lambda: connections.test(ref, ROOT)) == "stale_connection"
    after = stored(world)
    assert after.settings["base_url"] == "https://github.corp.example/api/v3"
    # Nothing of the stale success reached the new record: it is not healthy, not validated.
    assert (after.health.value, after.last_validated_at, after.validated_endpoint) == (
        "unknown",
        None,
        None,
    )
    assert after.validation_required is True and after.revision == tested.revision + 1
    actions = [action for action, _ in world.audit_actions("connection", "acme-github", None)]
    assert "connection.validated" not in actions
    assert "connection.validation_failed" in actions
    # The administrator reloads and tests what is actually stored.
    assert connections.test(ref, ROOT).health == "healthy"
    assert stored(world).validated_endpoint == stored(world).endpoint


def test_a_stale_failure_is_not_recorded_against_a_reconfigured_connection(hosted):
    world, connections = hosted, hosted.services.connections
    ref = c.ConnectionRef(connection_id="acme-github")
    assert connections.test(ref, ROOT).health == "healthy"
    view = connections.get(ref, ROOT)
    world.parts.probes["github"].failure = "endpoint_unreachable"
    _during_check(world, lambda: update(world, view, display_name="Renamed meanwhile"))
    assert code(lambda: connections.test(ref, ROOT)) == "stale_connection"
    after = stored(world)
    assert (after.display_name, after.health.value, after.last_error) == (
        "Renamed meanwhile",
        "healthy",
        None,
    )


def test_a_rotation_check_that_raced_a_disable_does_not_touch_the_record(hosted):
    world, connections = hosted, hosted.services.connections
    view = connections.get(c.ConnectionRef(connection_id="acme-github"), ROOT)
    _during_check(
        world,
        lambda: connections.set_status(
            c.SetConnectionStatus(
                connection_id="acme-github", enabled=False, expected_revision=view.revision
            ),
            ROOT,
        ),
    )
    rotate = c.RotateConnection(connection_id="acme-github")
    assert code(lambda: connections.rotate(rotate, ROOT)) == "stale_connection"
    after = stored(world)
    assert (after.status.value, after.health.value, after.secret_version) == (
        "disabled",
        "unknown",
        None,
    )


def test_two_administrators_testing_at_once_record_one_result(hosted):
    world, connections = hosted, hosted.services.connections
    ref = c.ConnectionRef(connection_id="acme-github")
    inner = []
    _during_check(world, lambda: inner.append(connections.test(ref, ROOT)))
    assert code(lambda: connections.test(ref, ROOT)) == "stale_connection"
    assert inner[0].health == "healthy"
    assert stored(world).revision == inner[0].revision


def test_the_checker_refuses_a_revision_that_is_no_longer_current(hosted):
    world = hosted
    from ai_dlc.application.connections.validation import StaleCheck

    view = world.services.connections.get(c.ConnectionRef(connection_id="acme-github"), ROOT)
    update(world, view, display_name="Moved on")
    with pytest.raises(StaleCheck):
        world.parts.checker.validate("acme-github", expected_revision=view.revision)
    assert world.parts.probes["github"].calls == []


def test_targets_name_their_connection_and_a_changed_connection_refuses_them(hosted):
    world, connections = hosted, hosted.services.connections
    ref = c.ConnectionRef(connection_id="acme-github")
    connections.test(ref, ROOT)
    found = connections.targets(c.ListTargets(connection_id="acme-github"), ROOT)
    assert (found.connection_id, found.connection_revision) == (
        "acme-github",
        stored(world).revision,
    )
    update(world, connections.get(ref, ROOT), display_name="Changed after discovery")
    assert code(lambda: assign(world, connection_revision=found.connection_revision)) == (
        "stale_connection"
    )
    # Tested and discovered again at the current revision, the same assignment is accepted.
    connections.test(ref, ROOT)
    fresh = connections.targets(c.ListTargets(connection_id="acme-github"), ROOT)
    assigned = assign(world, connection_revision=fresh.connection_revision)
    assert assigned.connection_id == "acme-github"
