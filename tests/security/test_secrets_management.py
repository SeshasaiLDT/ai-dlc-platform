"""Secrets and credential isolation (AIDLC-85). Synthetic values and local doubles only."""

import json
import logging
import pickle
import re
import subprocess
from pathlib import Path

import pytest
from support.deployment import (
    DB_PASSWORD,
    INITIATIVE,
    SECRET_NAME,
    ClientError,
    FakeSecretsManager,
    StagingWorld,
    step,
)

from ai_dlc.adapters.secrets import InMemorySecretStore, SecretsManagerStore
from ai_dlc.application.knowledge import KnowledgeError, RetrievalRequest
from ai_dlc.application.resource_bindings import (
    GitRepositoryBinding,
    JiraBinding,
    KnowledgeBinding,
    ResourceType,
)
from ai_dlc.application.resource_bindings.models import KnowledgeIsolation
from ai_dlc.application.secrets import (
    ConnectionSecrets,
    CredentialRejected,
    SecretAccessDeniedError,
    SecretMalformedError,
    SecretNotFoundError,
    SecretRef,
    SecretUnavailableError,
)
from ai_dlc.domain.identity import Principal
from ai_dlc.domain.initiative.enums import GitProvider

ROOT = Path(__file__).resolve().parents[2]
NAME = "aidlc/staging/connections/knowledge/shared-vector"
DOCUMENT = {"username": "reader", "password": "canary-pw-1", "host": "db.test", "port": 5432}


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def resolver(store, **options):
    options.setdefault("environment", "staging")
    return ConnectionSecrets(store, **options)


# -- references are names, never locations -----------------------------------------------------


def test_a_secret_name_is_derived_from_environment_type_and_alias_only():
    ref = SecretRef("aidlc", "staging", ResourceType.GIT_REPOSITORY, "github-main")
    assert ref.name == "aidlc/staging/connections/git-repository/github-main"


@pytest.mark.parametrize(
    "alias",
    [
        "arn:aws:secretsmanager:us-east-1:111122223333:secret:prod",
        "../production/connections/knowledge/shared",
        "shared/../../other",
        "db.internal.example.com",
        "https://vault.example/v1/secret",
        "UPPER",
        "a" * 81,
        "",
    ],
)
def test_an_alias_cannot_address_a_secret_outside_its_own_path(alias):
    store = InMemorySecretStore({NAME: DOCUMENT})
    with pytest.raises(SecretAccessDeniedError):
        resolver(store).resolve(ResourceType.KNOWLEDGE, alias, initiative_id=INITIATIVE)
    assert store.reads == []  # refused before any read


@pytest.mark.parametrize(
    "binding",
    [
        lambda: JiraBinding("https://jira.example.com", "site"),
        lambda: JiraBinding("token-ATATT3xFfGF0", "site"),
        lambda: GitRepositoryBinding(GitProvider.GITHUB, "ghp_abcdefghijklmnop", "o", "r"),
        lambda: KnowledgeBinding(
            "db.cluster-x.us-east-1.rds.amazonaws.com",
            "chunks",
            KnowledgeIsolation.SEPARATE_LOCATION,
        ),
        lambda: KnowledgeBinding(
            "postgres://u:p@h/db", "chunks", KnowledgeIsolation.SEPARATE_LOCATION
        ),
    ],
)
def test_a_resource_binding_cannot_hold_an_endpoint_or_a_credential(binding):
    with pytest.raises(ValueError):
        binding()


# -- values stay opaque -------------------------------------------------------------------------


def test_a_resolved_secret_does_not_leak_through_text_logs_or_serialization(caplog):
    secret = resolver(InMemorySecretStore({NAME: DOCUMENT})).resolve(
        ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE
    )
    assert secret.reveal("password") == "canary-pw-1" and secret.reveal("port") == "5432"
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("test").debug("secret=%s %r %s", secret, secret, [secret])
    rendered = f"{secret} {secret!r} {vars(secret) if hasattr(secret, '__dict__') else ''}"
    for text in (rendered, caplog.text, f"{ {'s': secret} }"):
        assert "canary-pw-1" not in text and "db.test" not in text
    with pytest.raises(TypeError):
        pickle.dumps(secret)
    with pytest.raises(TypeError):
        json.dumps(secret)
    with pytest.raises(AttributeError):
        secret.version_id = "x"


@pytest.mark.parametrize(
    "document",
    [
        "not json",
        "[]",
        "{}",
        '{"password": ""}',
        '{"password": 5.5}',
        '{"unexpected": "x"}',
        '{"password": "p", "allowed_initiatives": "all"}',
        '{"password": "p", "allowed_initiatives": []}',
    ],
)
def test_a_malformed_secret_document_is_refused_whole(document):
    store = InMemorySecretStore()
    store._versions[NAME] = [document]
    with pytest.raises(SecretMalformedError) as raised:
        resolver(store).resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)
    assert document not in str(raised.value) or document == "{}"


# -- least privilege ----------------------------------------------------------------------------


def test_a_workload_resolves_only_the_binding_types_it_was_composed_with():
    store = InMemorySecretStore(
        {NAME: DOCUMENT, "aidlc/staging/connections/jira/jira-main": {"token": "canary-jira"}}
    )
    agent = resolver(store, allowed_types=frozenset({ResourceType.KNOWLEDGE}))
    assert agent.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)
    with pytest.raises(SecretAccessDeniedError):
        agent.resolve(ResourceType.JIRA, "jira-main", initiative_id=INITIATIVE)
    assert store.reads == [NAME]
    nothing = resolver(store, allowed_types=frozenset())
    with pytest.raises(SecretAccessDeniedError):
        nothing.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)


def test_a_dedicated_connection_is_refused_to_another_initiative_even_when_bound_to_it():
    """A binding that points one initiative at another's dedicated connection yields nothing."""
    store = InMemorySecretStore({NAME: {**DOCUMENT, "allowed_initiatives": ["atlas-travel"]}})
    secrets = resolver(store)
    assert secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id="atlas-travel")
    with pytest.raises(SecretAccessDeniedError):
        secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)


def test_environments_and_prefixes_do_not_share_secrets():
    store = InMemorySecretStore({NAME: DOCUMENT})
    with pytest.raises(SecretNotFoundError):
        resolver(store, environment="production").resolve(
            ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE
        )
    with pytest.raises(SecretNotFoundError):
        resolver(store, prefix="other").resolve(
            ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE
        )


# -- the Secrets Manager adapter: denied, missing, unavailable -----------------------------------


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("AccessDeniedException", SecretAccessDeniedError),
        ("KMSAccessDeniedException", SecretAccessDeniedError),
        ("ResourceNotFoundException", SecretNotFoundError),
        ("InternalServiceError", SecretUnavailableError),
        ("ThrottlingException", SecretUnavailableError),
        ("InvalidRequestException", SecretUnavailableError),  # marked for deletion
    ],
)
def test_sdk_failures_become_stable_errors_without_the_sdk_message(code, error):
    class Client:
        def get_secret_value(self, **kwargs):
            raise ClientError(code)

    with pytest.raises(error) as raised:
        SecretsManagerStore(Client()).get(NAME)
    assert NAME not in str(raised.value) and "details withheld" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


def test_the_adapter_reads_the_current_version_only_and_rejects_binary_secrets():
    calls = []

    class Client:
        def get_secret_value(self, **kwargs):
            calls.append(kwargs)
            return {"SecretBinary": b"\x00", "VersionId": "v1"}

    with pytest.raises(SecretMalformedError):
        SecretsManagerStore(Client()).get(NAME)
    assert calls == [{"SecretId": NAME, "VersionStage": "AWSCURRENT"}]


def test_a_denied_secret_is_not_retried_and_denial_is_not_cached_as_success():
    manager = FakeSecretsManager()
    manager.rotate(NAME, DOCUMENT)
    manager.denied.add(NAME)
    secrets = resolver(SecretsManagerStore(manager))
    for _ in range(2):
        with pytest.raises(SecretAccessDeniedError):
            secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)
    assert manager.reads == [NAME, NAME]
    manager.denied.clear()
    assert secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)


# -- rotation ------------------------------------------------------------------------------------


def test_values_are_cached_briefly_then_read_again():
    clock, store = Clock(), InMemorySecretStore({NAME: DOCUMENT})
    secrets = resolver(store, ttl_seconds=300, clock=clock)
    first = secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)
    store.rotate(NAME, {**DOCUMENT, "password": "canary-pw-2"})
    clock.now = 299
    assert (
        secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE) is first
    )
    clock.now = 301
    later = secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)
    assert later.reveal("password") == "canary-pw-2" and len(store.reads) == 2


def test_a_rotated_credential_is_picked_up_on_rejection_exactly_once():
    store = InMemorySecretStore({NAME: DOCUMENT})
    secrets = resolver(store)
    secrets.resolve(ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE)
    store.rotate(NAME, {**DOCUMENT, "password": "canary-pw-2"})
    used = []

    def use(secret):
        used.append(secret.reveal("password"))
        if used[-1] != "canary-pw-2":
            raise CredentialRejected
        return "connected"

    outcome = secrets.with_rotation(
        ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE, use=use
    )
    assert outcome == "connected" and used == ["canary-pw-1", "canary-pw-2"]


def test_a_rejected_current_credential_fails_without_a_retry_loop():
    store = InMemorySecretStore({NAME: DOCUMENT})
    secrets = resolver(store)
    attempts = []

    def use(secret):
        attempts.append(1)
        raise CredentialRejected

    with pytest.raises(CredentialRejected):
        secrets.with_rotation(
            ResourceType.KNOWLEDGE, "shared-vector", initiative_id=INITIATIVE, use=use
        )
    assert len(attempts) == 1 and len(store.reads) == 2  # one re-read, same version, stop


# -- through the deployed composition: retrieval keeps working across a rotation ------------------


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr("ai_dlc.deployment.control_plane._stdout_line", lambda line: None)
    monkeypatch.setattr(logging.getLogger("ai_dlc.trace"), "disabled", True)
    return StagingWorld(tmp_path)


def retrieve(world, source="architecture"):
    knowledge = world.hosts[next(iter(world.hosts))].deps.knowledge
    return knowledge.retrieve(
        RetrievalRequest(initiative_id=INITIATIVE, sources=(source,), query="confirmation"),
        Principal("dana", "oidc"),
    )


def test_retrieval_survives_a_database_password_rotation(world):
    assert len(retrieve(world).chunks) == 1
    world.postgres.accepted_password = "canary-db-password-rotated"
    world.secrets.rotate(
        SECRET_NAME,
        {"username": "aidlc_reader", "password": "canary-db-password-rotated",
         "host": "db.internal.test", "port": 5432, "dbname": "knowledge"},
    )  # fmt: skip
    assert len(retrieve(world).chunks) == 1
    assert [password for _, password in world.postgres.logins] == [
        DB_PASSWORD,
        DB_PASSWORD,  # the cached value, rejected
        "canary-db-password-rotated",
    ]


def test_denied_or_missing_database_credentials_fail_retrieval_closed(world):
    world.secrets.denied.add(SECRET_NAME)
    world.search._secrets._cache.clear()
    with pytest.raises(KnowledgeError) as raised:
        retrieve(world)
    assert raised.value.code == "knowledge_unavailable"
    assert world.postgres.logins == []
    # Through an agent: the task reports the source as unavailable and cites nothing from it.
    ref = world.task(step("investigation"))
    world.call("task.resume", ref)
    world.run_detached()
    _, done = world.call("task.status", ref)
    output = done["execution"]["steps"][0]["result"]["output"] or {}
    assert output.get("evidence", []) == []
    assert SECRET_NAME not in json.dumps(done) and "AccessDenied" not in json.dumps(done)


def test_the_control_plane_is_composed_without_any_secret_store():
    import inspect

    from ai_dlc.deployment import lambda_entry

    assert "secretsmanager" not in inspect.getsource(lambda_entry)


@pytest.mark.parametrize("store", [None, "seed", "dynamodb"])
def test_the_control_plane_builds_no_secret_client_in_any_configuration_mode(monkeypatch, store):
    """Administering connections does not change this: validation runs in its own function."""
    from ai_dlc.deployment import lambda_entry

    asked: list[tuple[str, ...]] = []

    class Stop(Exception):
        pass

    def clients(region, *names):
        asked.append(names)
        raise Stop

    monkeypatch.setattr(lambda_entry, "boto_clients", clients)
    environ = {
        "AIDLC_DEPLOY_ENVIRONMENT": "staging",
        "AIDLC_DEPLOY_BUILD_ID": "b1",
        "AIDLC_DEPLOY_REGION": "us-east-1",
        "AIDLC_DEPLOY_TABLE_NAME": "aidlc-staging",
        "AIDLC_DEPLOY_PAYLOAD_BUCKET": "payloads",
        "AIDLC_DEPLOY_ARTIFACT_BUCKETS": '{"artifacts": "artifacts"}',
        "AIDLC_DEPLOY_OIDC_ISSUER": "https://idp.staging.test/pool",
        "AIDLC_DEPLOY_OIDC_JWKS_URI": "https://idp.staging.test/pool/.well-known/jwks.json",
        "AIDLC_DEPLOY_OIDC_AUDIENCES": "client",
        "AIDLC_DEPLOY_SEED_URI": "s3://config/seed/staging.json",
        "AIDLC_DEPLOY_AGENT_ENDPOINTS": "{}",
        **({} if store is None else {"AIDLC_DEPLOY_CONFIGURATION_STORE": store}),
    }
    monkeypatch.setattr(lambda_entry.os, "environ", environ)
    with pytest.raises(Stop):
        lambda_entry._build()
    assert "secretsmanager" not in asked[0]


def test_connection_administration_never_reads_a_secret_in_the_control_plane():
    """The store the control plane is given refuses every read, and the modules that make up
    connection administration contain no secret read to refuse."""
    import inspect

    from ai_dlc.application.console import connections
    from ai_dlc.application.secrets import SecretAccessDeniedError
    from ai_dlc.deployment import control_plane

    with pytest.raises(SecretAccessDeniedError):
        control_plane.NoSecretAccess().get("aidlc/staging/connections/jira/anything")
    source = inspect.getsource(connections)
    for read in (".resolve(", ".resolve_for(", ".with_rotation(", ".reveal("):
        assert read not in source, read
    plane = inspect.getsource(control_plane)
    assert "platform.secrets(" not in plane and "SecretsManagerStore" not in plane
    assert "attach_live_probes" not in plane and "PgVectorProbe" not in plane


# -- nothing secret-shaped is committed -----------------------------------------------------------

_SECRET_PATTERNS = {
    "AWS access key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "private key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    "Atlassian token": re.compile(r"\bATATT3[A-Za-z0-9_\-=]{20,}"),
    "database endpoint": re.compile(
        r"\b[a-z0-9-]+\.[a-z0-9]{12}\.[a-z0-9-]+\.rds\.amazonaws\.com\b"
    ),
    "connection string": re.compile(r"\b(?:postgres(?:ql)?|mysql)://[^\s:@/]+:[^\s@/]+@"),
    # Documentation account IDs are the only ones a checked-in ARN may carry.
    "account-bound ARN": re.compile(
        r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:"
        r"(?!111122223333|123456789012|000000000000)\d{12}:"
    ),
}
_SCANNED = ("configs", "infrastructure", "src", "docs", ".github", "scripts", "sdk")


def test_tracked_configuration_and_source_hold_no_secret_shaped_values():
    listed = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "--", *_SCANNED],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.split("\n")  # fmt: skip
    findings = []
    for name in filter(None, listed):
        path = ROOT / name
        if not path.is_file() or path.stat().st_size > 2_000_000:
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        for label, pattern in _SECRET_PATTERNS.items():
            if pattern.search(text):
                findings.append(f"{name}: {label}")
    assert findings == []


def test_profiles_and_seeds_validate_only_aliases():
    """Every checked-in profile and seed loads through models that reject locators."""
    from ai_dlc.deployment.seed import load_seed
    from ai_dlc.domain.initiative import load_initiative_profile

    for path in (ROOT / "configs/initiatives").rglob("*.yaml"):
        text = path.read_text()
        load_initiative_profile(path)
        assert not re.search(r"password|secret|token\s*:|amazonaws\.com|://", text, re.I), path
    seed = load_seed(str(ROOT / "configs/deployments/staging.example.yaml"))
    assert [binding.typed() for binding in seed.resource_bindings]
