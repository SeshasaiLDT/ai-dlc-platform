"""The AWS deployment composition (``ai_dlc.deployment``) built over local doubles.

Real: everything in ``ai_dlc.deployment`` and beneath it: the Lambda adapter, the OIDC token
verifier (real RS256 signatures from a key made here), the seed loader, the control plane, the
five capability hosts, the Bedrock and pgvector adapters and the Secrets Manager adapter.

Doubles, at the AWS SDK edge only: the DynamoDB and S3 clients (the repository's local ones), a
Bedrock runtime client that returns scripted replies, a Secrets Manager client backed by a dict,
a PostgreSQL connection that evaluates the adapter's own SQL filters over in-memory rows, and an
in-process transport for the A2A hop.
"""

from __future__ import annotations

import base64
import io
import json
import re
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
from a2a.client import ClientConfig, ClientFactory
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from ai_dlc.adapters.connections.dynamodb import DynamoDbConnectionRepository
from ai_dlc.adapters.dynamodb.local import LocalDynamoDbClient
from ai_dlc.adapters.dynamodb.schema import table_definition
from ai_dlc.adapters.knowledge import BedrockEmbedder, PgVectorSearch
from ai_dlc.adapters.orchestrator.lambda_handler import LambdaAdapter
from ai_dlc.adapters.s3.local import LocalS3Client
from ai_dlc.adapters.secrets import SecretsManagerStore
from ai_dlc.application.knowledge.models import ChunkMetadata
from ai_dlc.application.resource_bindings import ResourceType
from ai_dlc.composition.capability_agents import CapabilityHost, CapabilityHostConfig
from ai_dlc.deployment.agents import build_agent_dependencies
from ai_dlc.deployment.config import load_config
from ai_dlc.deployment.connection_validator import build_validator
from ai_dlc.deployment.control_plane import build_control_plane
from ai_dlc.deployment.lambda_entry import DETACHED
from ai_dlc.deployment.platform import AwsClients, build_platform
from ai_dlc.deployment.seed import load_seed
from ai_dlc.domain.identity import Capability
from support.capability_runtime import final_step, tool_step
from support.fullstack import Dispatch, ModelEdge

ROOT = Path(__file__).resolve().parents[2]
INITIATIVE = "travel-platform"
ISSUER = "https://idp.staging.test/pool"
AUDIENCE = "aidlc-ui-client"
ENVIRONMENT = "staging"
TABLE, PAYLOADS, ARTIFACTS, CONFIG = "aidlc-staging", "payloads", "artifacts", "config"
SECRET_NAME = "aidlc/staging/connections/knowledge/shared-vector"
DB_PASSWORD = "canary-db-password-7f3a"
COLUMNS = tuple(ChunkMetadata.model_fields)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Identity:
    """A local identity provider: one RSA key, its JWKS, and tokens signed with it."""

    def __init__(self, kid: str = "key-1") -> None:
        self.kid = kid
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.fetches = 0

    def jwks(self) -> dict:
        self.fetches += 1
        numbers = self.key.public_key().public_numbers()
        size = (numbers.n.bit_length() + 7) // 8
        return {
            "keys": [
                {
                    "kty": "RSA",
                    "use": "sig",
                    "alg": "RS256",
                    "kid": self.kid,
                    "n": _b64(numbers.n.to_bytes(size, "big")),
                    "e": _b64(numbers.e.to_bytes(3, "big")),
                }
            ]
        }

    def token(self, subject: str | None = "dana", *, header=None, key=None, **claims) -> str:
        now = int(time.time())
        body = {
            "iss": ISSUER,
            "sub": subject,
            "client_id": AUDIENCE,
            "token_use": "access",
            "iat": now,
            "exp": now + 600,
            **claims,
        }
        body = {name: value for name, value in body.items() if value is not None}
        head = {"alg": "RS256", "typ": "JWT", "kid": self.kid, **(header or {})}
        signing = f"{_b64(json.dumps(head).encode())}.{_b64(json.dumps(body).encode())}"
        signature = (key or self.key).sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing}.{_b64(signature)}"


class ClientError(Exception):
    def __init__(self, code: str) -> None:
        self.response = {"Error": {"Code": code, "Message": f"{code}: details withheld"}}
        super().__init__(code)


class FakeSecretsManager:
    """The Secrets Manager client edge. ``deny`` and ``rotate`` arrange scenarios."""

    def __init__(self) -> None:
        self.versions: dict[str, list[dict]] = {}
        self.denied: set[str] = set()
        self.reads: list[str] = []

    def rotate(self, name: str, document: dict) -> None:
        self.versions.setdefault(name, []).append(document)

    def get_secret_value(self, *, SecretId, VersionStage):  # noqa: N803 - SDK parameter names
        self.reads.append(SecretId)
        if SecretId in self.denied:
            raise ClientError("AccessDeniedException")
        versions = self.versions.get(SecretId)
        if not versions:
            raise ClientError("ResourceNotFoundException")
        return {"SecretString": json.dumps(versions[-1]), "VersionId": f"v{len(versions)}"}


class FakeBedrock:
    """The Bedrock runtime client edge: scripted model replies and a fixed-size embedding."""

    def __init__(self) -> None:
        self.queues: dict[str, list] = {}
        self.script: list = []  # replies used first, whatever the capability
        self.prompts: list[str] = []
        self.models: list[str] = []
        self.seen: dict[str, int] = {}
        self.delay = 0.0

    def enqueue(self, capability: str, *replies) -> None:
        self.queues.setdefault(capability, []).extend(replies)

    def converse(self, *, modelId, messages, inferenceConfig):  # noqa: N803
        prompt = messages[0]["content"][0]["text"]
        self.prompts.append(prompt)
        self.models.append(modelId)
        if self.delay:
            time.sleep(self.delay)
        capability = "change_impact" if "impact of a proposed change" in prompt else "investigation"
        queue = self.script or self.queues.get(capability, [])
        if queue:
            reply = queue.pop(0)
        else:
            # One evidence search, then the answer that cites it (as the hosted agents expect).
            first = "[ev-1]" not in prompt
            reply = (
                tool_step("knowledge_search", source="architecture", query="confirmation")
                if first
                else ModelEdge.default(capability, None, first=False)
            )
        if isinstance(reply, Exception):
            raise reply
        return {
            "output": {"message": {"content": [{"text": reply}]}},
            "usage": {"inputTokens": 120, "outputTokens": 40},
            "stopReason": "end_turn",
        }

    def invoke_model(self, *, modelId, contentType, accept, body):  # noqa: N803
        size = json.loads(body)["dimensions"]
        return {"body": io.BytesIO(json.dumps({"embedding": [0.1] * size}).encode())}


class FakePostgres:
    """A PostgreSQL edge that applies the filters in the adapter's own statement.

    It reads the ``"column" = %s`` conditions out of the SQL it is given and applies them, in
    order, to rows held in memory. A statement without a filter returns every row, so a query
    that forgot its initiative filter is visible to a test as a leak.
    """

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.statements: list[tuple[str, tuple]] = []
        self.logins: list[tuple[str, str]] = []
        self.accepted_password = DB_PASSWORD
        self.closed = 0

    def add(self, initiative: str, source: str, text: str, **changes) -> None:
        self.rows.append(
            {
                "content": text,
                "initiative_id": initiative,
                "knowledge_source_id": source,
                "source_class": "design_document",
                "repository": None,
                "document_id": "adr-1",
                "path": None,
                "revision": "v1",
                "content_sha256": "b" * 64,
                "chunk_index": 0,
                "ingestion_id": "ing-1",
                "ingested_at": datetime(2026, 10, 1, tzinfo=UTC),
                "embedding_profile": "titan-v2-1024",
                "language": None,
                **changes,
            }
        )

    def connect(self, secret):
        from ai_dlc.application.secrets import CredentialRejected

        login = (secret.reveal("username"), secret.reveal("password"))
        self.logins.append(login)
        if login[1] != self.accepted_password:
            raise CredentialRejected
        return _Connection(self)


class _Connection:
    def __init__(self, database: FakePostgres) -> None:
        self._database, self._result = database, []

    def cursor(self):
        return self

    def execute(self, sql, parameters=()):
        self._database.statements.append((sql, tuple(parameters)))
        if not sql.startswith("SELECT"):
            return
        where = sql.split(" WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
        values = list(parameters[1:-2])
        rows = list(self._database.rows)
        for condition in where.split(" AND "):
            column, value = re.match(r'"(\w+)"', condition).group(1), values.pop(0)
            if " LIKE " in condition:
                prefix = value[:-1].replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")
                rows = [row for row in rows if (row[column] or "").startswith(prefix)]
            else:
                rows = [row for row in rows if row[column] == value]
        self._result = [
            (row["content"], 0.9, *(row[name] for name in COLUMNS))
            for row in rows[: parameters[-1]]
        ]

    def fetchall(self):
        return self._result

    def rollback(self):
        pass

    def close(self):
        self._database.closed += 1


def api_event(operation: str | None, request: dict | None, token: str | None, **changes) -> dict:
    """An API Gateway HTTP API (payload 2.0) event for ``POST /invocations``."""
    body = json.dumps({"operation": operation, "request": request})
    event = {
        "version": "2.0",
        "rawPath": "/invocations",
        "headers": {"Content-Type": "application/json"},
        "requestContext": {"http": {"method": "POST", "path": "/invocations"}},
        "body": body,
        "isBase64Encoded": False,
    }
    if token is not None:
        event["headers"]["Authorization"] = f"Bearer {token}"
    event.update(changes)
    return event


def render_seed(tmp_path: Path, subjects: dict[str, str], developer_permissions=()) -> Path:
    """The checked-in example seed with its placeholders filled for a test."""
    text = (ROOT / "configs/deployments/staging.example.yaml").read_text()
    text = text.replace("../initiatives/", f"{ROOT}/configs/initiatives/")
    replacements = {
        "REPLACE-WITH-SUBJECT-OF-A-STAGING-DEVELOPER": subjects["developer"],
        "REPLACE-WITH-SUBJECT-OF-A-STAGING-VIEWER": subjects["viewer"],
        "REPLACE-WITH-BEDROCK-MODEL-ID": "model-a.v1",
        "REPLACE-WITH-SECOND-BEDROCK-MODEL-ID": "model-b.v1",
        "replace-with-model-family": "family-a",
        "replace-with-second-model-family": "family-b",
    }
    for placeholder, value in sorted(replacements.items(), key=lambda item: -len(item[0])):
        text = text.replace(placeholder, value)
    if developer_permissions:
        granted = "[knowledge.read, artifact.read, artifact.write"
        assert granted in text
        text = text.replace(granted, granted + ", " + ", ".join(developer_permissions), 1)
    path = tmp_path / "seed.yaml"
    path.write_text(text)
    return path


class FakeLambda:
    """Synchronous invocation of in-process handlers, with Lambda's response shape."""

    def __init__(self, functions: dict) -> None:
        self.functions, self.invocations, self.fail = functions, [], None

    def invoke(self, *, FunctionName, InvocationType, Payload):  # noqa: N803
        import io

        event = json.loads(Payload)
        self.invocations.append((FunctionName, event))
        if self.fail == "throttle":
            raise RuntimeError("TooManyRequestsException")
        if self.fail == "crash":
            return {
                "StatusCode": 200,
                "FunctionError": "Unhandled",
                "Payload": io.BytesIO(b'{"errorMessage": "boom"}'),
            }
        body = json.dumps(self.functions[FunctionName](event)).encode()
        return {"StatusCode": 200, "Payload": io.BytesIO(body)}


class StagingWorld:
    def __init__(
        self,
        tmp_path: Path,
        *,
        detach: bool = True,
        developer_permissions=(),
        environ: dict[str, str] | None = None,
        bedrock=None,
        rerank=None,
        connect=None,
        connection: dict | None = None,
        http_clients=None,
        gateway_transport=None,
    ) -> None:
        """``connect`` switches knowledge to the deployed composition over a real database:
        the agents then build their own search, embedder, reranker and hybrid retriever from
        ``environ``, exactly as ``ai_dlc.deployment.agents.dependencies`` does."""
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.identity = Identity()
        self.bedrock, self.postgres, self.secrets = (
            bedrock or FakeBedrock(),
            FakePostgres(),
            FakeSecretsManager(),
        )
        self.secrets.rotate(
            SECRET_NAME,
            connection
            or {"username": "aidlc_reader", "password": DB_PASSWORD, "host": "db.internal.test",
                "port": 5432, "dbname": "knowledge", "engine": "postgres"},
        )  # fmt: skip
        self.postgres.add(INITIATIVE, "architecture", "Confirmations call the email provider.")
        self.clients = AwsClients(
            dynamodb=LocalDynamoDbClient(table_definition(TABLE)),
            s3=LocalS3Client(PAYLOADS, ARTIFACTS, CONFIG),
            secretsmanager=self.secrets,
            bedrock_runtime=self.bedrock,
            bedrock_agent_runtime=rerank,
        )
        seed_path = render_seed(
            tmp_path, {"developer": "dana", "viewer": "vic"}, developer_permissions
        )
        hosts = {c: f"{c.value.replace('_', '-')}.agents.test" for c in Capability}
        self.environ = {
            "AIDLC_DEPLOY_ENVIRONMENT": ENVIRONMENT,
            "AIDLC_DEPLOY_BUILD_ID": "test-build",
            "AIDLC_DEPLOY_REGION": "us-east-1",
            "AIDLC_DEPLOY_TABLE_NAME": TABLE,
            "AIDLC_DEPLOY_PAYLOAD_BUCKET": PAYLOADS,
            "AIDLC_DEPLOY_ARTIFACT_BUCKETS": json.dumps({"artifacts": ARTIFACTS}),
            "AIDLC_DEPLOY_OIDC_ISSUER": ISSUER,
            "AIDLC_DEPLOY_OIDC_JWKS_URI": f"{ISSUER}/.well-known/jwks.json",
            "AIDLC_DEPLOY_OIDC_AUDIENCES": AUDIENCE,
            "AIDLC_DEPLOY_SEED_URI": str(seed_path),
            "AIDLC_DEPLOY_AGENT_ENDPOINTS": json.dumps(
                {c.value: f"https://{host}/" for c, host in hosts.items()}
            ),
            "AIDLC_DEPLOY_EMBEDDING_MODEL_ID": "embed-model.v2",
            "AIDLC_DEPLOY_CONNECTION_VALIDATOR": "validator-providers",
            "AIDLC_DEPLOY_KNOWLEDGE_VALIDATOR": "validator-knowledge",
            **(environ or {}),
        }
        self.config = load_config(self.environ)
        self.seed = load_seed(self.config.seed_uri)
        self.platform = build_platform(
            self.config, self.seed, self.clients, jwks=self.identity.jwks
        )
        (tmp_path / "workspaces").mkdir(exist_ok=True)
        self.search = None
        if connect is None:
            self.search = PgVectorSearch(
                self.platform.secrets(ResourceType.KNOWLEDGE),
                BedrockEmbedder(
                    self.bedrock,
                    model_id="embed-model.v2",
                    dimensions=1024,
                    profile="titan-v2-1024",
                ),
                self.postgres.connect,
            )
        self.dispatch = Dispatch()
        self.hosts: dict[Capability, CapabilityHost] = {}
        for capability, host_name in hosts.items():
            dependencies = build_agent_dependencies(
                self.platform,
                vector_search=self.search,
                workspace_root=tmp_path / "workspaces",
                gateway_transport=gateway_transport,
                **({} if connect is None else {"connect": connect}),
            )
            host = CapabilityHost(
                CapabilityHostConfig(
                    capability=capability,
                    public_url=f"https://{host_name}/",
                    resource_environment=ENVIRONMENT,
                    endpoint_path="/",
                    bind_port=9000,
                ),
                dependencies,
            )
            self.hosts[capability] = host
            self.dispatch.add(host_name, host.app)
        self.health = {capability: "healthy" for capability in Capability}
        # The two validation functions, each over its own scope, reached as the control
        # plane reaches them in AWS: by name, through a Lambda client, as JSON.
        self.validators = FakeLambda(
            {
                f"validator-{scope}": build_validator(
                    scope=scope,
                    connections=DynamoDbConnectionRepository(self.clients.dynamodb, TABLE),
                    secret_store=SecretsManagerStore(self.secrets),
                    environment=ENVIRONMENT,
                    connection_hosts=self.config.connection_hosts,
                    http_clients=http_clients,
                    connect=lambda secret, timeout=10: self.postgres.connect(secret),
                )
                for scope in ("providers", "knowledge")
            }
        )
        self.app = build_control_plane(
            self.control_platform, client_factory=self.client, probe=lambda c: self.health[c]
        )
        self.detached: list[dict] = []
        self._detach = detach
        self.adapter = self.environment(self.app)

    @property
    def control_platform(self):
        """The platform as the control plane holds it: no secret store at all."""
        return replace(
            self.platform,
            clients=replace(self.platform.clients, secretsmanager=None, lambda_=self.validators),
        )

    def environment(self, app=None) -> LambdaAdapter:
        """Another Lambda execution environment: a cold start over the same durable state."""
        app = app or build_control_plane(
            self.control_platform, client_factory=self.client, probe=lambda c: self.health[c]
        )
        return LambdaAdapter(
            app, detach=self.detached.append if self._detach else None, detached=DETACHED
        )

    def client(self, card):
        http = httpx.AsyncClient(transport=self.dispatch)
        return ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create(card)

    def call(self, operation, request, *, subject="dana", token=None, adapter=None):
        token = token if token is not None else self.identity.token(subject)
        response = (adapter or self.adapter)(api_event(operation, request, token))
        return response["statusCode"], json.loads(response["body"])

    def run_detached(self) -> int:
        """Deliver queued asynchronous invocations, as the Lambda service would."""
        count = 0
        while self.detached:
            self.adapter(self.detached.pop(0))
            count += 1
        return count

    def task(self, *steps, subject="dana"):
        _, workspace = self.call(
            "workspace.create", {"initiative_id": INITIATIVE, "name": "W"}, subject=subject
        )
        base = {"initiative_id": INITIATIVE, "workspace_id": workspace["workspace_id"]}
        _, task = self.call("task.create", {**base, "title": "T"}, subject=subject)
        ref = {**base, "task_id": task["task_id"]}
        planned = self.call("task.submit_plan", {**ref, "steps": list(steps)}, subject=subject)
        assert planned[0] == 200, planned
        started = self.call("task.start", ref, subject=subject)
        assert started[0] == 200, started
        return ref


def step(capability: str, step_id: str | None = None, dependencies=(), **input_fields):
    defaults = {
        "investigation": {"objective": "why is confirmation slow?"},
        "change_impact": {
            "objective": "assess the impact of a proposed change",
            "change_description": "rename the confirmation field",
        },
    }
    return {
        "step_id": step_id or capability,
        "capability": capability,
        "dependencies": list(dependencies),
        "invocation": {"input": input_fields or defaults.get(capability, {"objective": "x"})},
        "expected_output": {"type": "object"},
    }


__all__ = [
    "AUDIENCE",
    "DB_PASSWORD",
    "INITIATIVE",
    "ISSUER",
    "SECRET_NAME",
    "ClientError",
    "FakePostgres",
    "FakeSecretsManager",
    "Identity",
    "StagingWorld",
    "api_event",
    "final_step",
    "step",
]
