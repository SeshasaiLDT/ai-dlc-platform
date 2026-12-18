"""Offline pieces for connection administration tests.

Real: the connection service, the provider catalog and its settings validation, the secret
service (naming, parsing, initiative scoping, rotation), the Resource Binding registry, the
model registry services and the audit trail. Doubles: the secret store (in memory, standing in
for AWS Secrets Manager), the providers' live checks (``FakeProbe``) and the model inventory.
"""

from ai_dlc.adapters.connections.in_memory import InMemoryConnectionRepository
from ai_dlc.adapters.model_registry import InMemoryModelRegistryRepository
from ai_dlc.adapters.resource_bindings import InMemoryResourceBindingRepository
from ai_dlc.adapters.secrets import InMemorySecretStore
from ai_dlc.application.audit.trail import BindingAuditBridge
from ai_dlc.application.connections.catalog import default_catalog
from ai_dlc.application.connections.ports import DiscoveredTarget, ProbeFailure
from ai_dlc.application.connections.validation import LocalConnectionChecker
from ai_dlc.application.console.connections import RetrievalView
from ai_dlc.application.console.models import AvailableModel
from ai_dlc.application.model_registry import ModelRegistryAdmin, ModelRegistryReader
from ai_dlc.application.resource_bindings import ResourceBindingRegistry
from ai_dlc.application.secrets import ConnectionSecrets, CredentialRejected

ENVIRONMENT = "runtime"
TARGETS = {
    "github": (("trusted-owner", "trusted-repository"), ("trusted-owner", "billing-service")),
    "gitlab": (("trusted-owner", "trusted-repository"),),
    "bitbucket": (("trusted-owner", "trusted-repository"),),
}
# Each HTTP secret names the host it may be sent to, as an operator would write it.
SECRETS = {
    "github": {"token": "ghp-not-a-real-token", "allowed_hosts": ["api.github.com"]},
    "gitlab": {"token": "glpat-not-a-real-token", "allowed_hosts": ["gitlab.com"]},
    "bitbucket": {
        "username": "svc",
        "password": "app-password-not-real",
        "allowed_hosts": ["api.bitbucket.org"],
    },
    "jira": {
        "username": "svc@example.com",
        "token": "jira-token-not-real",
        "allowed_hosts": ["example.atlassian.net"],
    },
    "servicenow": {
        "username": "svc",
        "password": "snow-password-not-real",
        "allowed_hosts": ["example.service-now.com"],
    },
    "pgvector": {
        "username": "reader",
        "password": "pg-password-not-real",
        "host": "db.example.internal",
        "port": 5432,
        "dbname": "knowledge",
    },
}
RETRIEVAL = RetrievalView(
    mode="hybrid",
    reranking=True,
    embedding_profile="titan-v2-1024",
    embedding_dimensions=1024,
    candidates_per_leg=30,
    rerank_candidates=20,
)


class FakeProbe:
    """One provider's live check, scripted. ``failure`` is an error code, or None to pass."""

    def __init__(self, provider_id: str) -> None:
        self.provider_id, self.failure = provider_id, None
        self.rejected_versions: set[str] = set()
        self.raises: Exception | None = None
        self.calls: list[tuple[str, str, str]] = []
        # Called once while a check is in flight, where another administrator can act.
        self.during = None

    def _run(self, action, endpoint, secret) -> None:
        self.calls.append((action, endpoint.connection_id, secret.version_id))
        if self.during is not None:
            hook, self.during = self.during, None
            hook()
        if self.raises is not None:
            raise self.raises
        if self.failure == "credential_rejected" or secret.version_id in self.rejected_versions:
            raise CredentialRejected
        if self.failure is not None:
            raise ProbeFailure(self.failure)

    def validate(self, endpoint, secret, *, timeout) -> None:
        self._run("validate", endpoint, secret)

    def discover(self, endpoint, secret, *, query, limit, timeout):
        self._run("discover", endpoint, secret)
        if self.provider_id in TARGETS:
            found = tuple(
                DiscoveredTarget(
                    f"{owner}/{name}", f"{owner}/{name}", {"owner": owner, "repository": name}, True
                )
                for owner, name in TARGETS[self.provider_id]
            )
        elif self.provider_id == "jira":
            found = tuple(DiscoveredTarget(key, f"Project {key}", {}) for key in ("ABC", "XYZ"))
        elif self.provider_id == "servicenow":
            found = (DiscoveredTarget("incident", "Incident", {"table": "incident"}),)
        else:
            found = tuple(
                DiscoveredTarget(
                    f"public.{table}", f"public.{table}", {"table": table, "namespace": "public"}
                )
                for table in ("knowledge_chunks", "runbook_chunks")
            )
        if query:
            found = tuple(item for item in found if query.lower() in item.name.lower())
        return found[:limit]


class FakeInventory:
    def __init__(self) -> None:
        self.fail = False

    def list_available(self):
        if self.fail:
            raise RuntimeError("AccessDeniedException: arn:aws:iam::123456789012:role/x")
        return (
            AvailableModel(
                model_identifier="anthropic.claude-haiku-4-5-20251001-v1:0",
                name="Claude Haiku 4.5",
                provider="Anthropic",
                kind="foundation_model",
                region="us-east-1",
                input_modalities=("TEXT", "IMAGE"),
            ),
            AvailableModel(
                model_identifier="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
                name="US Claude Sonnet 4.5",
                provider="Anthropic",
                kind="inference_profile",
                region="us-east-1",
            ),
        )


class ConnectionParts:
    """Everything ``build_console_services`` needs for connections and models."""

    def __init__(
        self,
        authorization,
        audit,
        *,
        environment=ENVIRONMENT,
        connections=None,
        binding_repository=None,
        model_repository=None,
        clock=None,
    ):
        self.environment = environment
        self.catalog = default_catalog()
        self.probes = {}
        for descriptor in self.catalog.list():
            self.probes[descriptor.provider_id] = FakeProbe(descriptor.provider_id)
            self.catalog.attach_probe(descriptor.provider_id, self.probes[descriptor.provider_id])
        self.secret_store = InMemorySecretStore()
        # No caching: every read reaches the store, so a test sees each one.
        self.secrets = ConnectionSecrets(self.secret_store, environment=environment, ttl_seconds=0)
        self.connections = connections or InMemoryConnectionRepository()
        self.binding_repository = binding_repository or InMemoryResourceBindingRepository()
        options = {} if clock is None else {"clock": clock}
        self.bindings = ResourceBindingRegistry(
            self.binding_repository,
            BindingAuditBridge(audit),
            environments=frozenset({environment}),
            **options,
        )
        # In AWS this runs in the validation function; here it is in process.
        self.checker = LocalConnectionChecker(self.connections, self.secrets, self.catalog)
        self.model_repository = model_repository or InMemoryModelRegistryRepository()
        self.model_admin = ModelRegistryAdmin(self.model_repository, authorization, **options)
        self.model_reader = ModelRegistryReader(self.model_repository)
        self.inventory = FakeInventory()

    def secret_name(self, provider_id: str, connection_id: str) -> str:
        resource_type = self.catalog.get(provider_id).resource_type
        return self.secrets.reference(resource_type, connection_id)

    def put_secret(self, provider_id: str, connection_id: str, document=None) -> str:
        return self.secret_store.rotate(
            self.secret_name(provider_id, connection_id), document or SECRETS[provider_id]
        )

    def console_arguments(self) -> dict:
        return dict(
            connections=self.connections,
            connection_catalog=self.catalog,
            connection_secrets=self.secrets,
            connection_checker=self.checker,
            bindings=self.bindings,
            retrieval=RETRIEVAL,
            model_admin=self.model_admin,
            model_reader=self.model_reader,
            model_inventory=self.inventory,
        )
