"""Offline harness for the production capability-agent composition.

Real: bearer authentication service, initiative/role resolution, gateway runtime, tool policy,
resource bindings, knowledge service, model governance (admission, routing, ledger), artifact
service, local workspace stack, check records, A2A server adapter and ASGI boundary.
Doubles live only at the edges: the model provider, the provider token validation, the vector
rows, git source and the storage clients behind the services.
"""

import json
from datetime import UTC, datetime, timedelta

import httpx
from a2a.types import Message, Part, Role, SendMessageRequest
from google.protobuf import json_format
from google.protobuf.struct_pb2 import Struct, Value
from test_model_governance import FakeProvider
from test_model_governance import World as GovWorld

from ai_dlc.adapters.authentication.testing import DeterministicTestProvider
from ai_dlc.application.agent_harness import InMemoryIdempotencyStore
from ai_dlc.application.authentication import AuthenticationService
from ai_dlc.application.capability_agents.checks import InMemoryCheckRecordStore
from ai_dlc.application.capability_agents.settings import (
    CapabilityPolicy,
    InitiativeCapabilitySettings,
    StaticCapabilitySettings,
)
from ai_dlc.composition.capability_agents import (
    CapabilityHost,
    CapabilityHostConfig,
    CapabilityHostDependencies,
)
from ai_dlc.domain.authorization import RoleGrant, RolePolicy
from ai_dlc.domain.identity import Capability
from support.capability_runtime import GovernedRuntime, ScriptedModel, final_step
from support.enterprise import USER

INITIATIVE = "travel-platform"
DEPLOYMENTS = {
    "gen-a": {"model_family": "fam-a"},
    "rev-b": {"provider_id": "prov-b", "model_identifier": "m-b", "model_family": "fam-b"},
}


class Answering(FakeProvider):
    """The model-provider edge: scripted replies, governed accounting above it."""

    def __init__(self, script: ScriptedModel):
        super().__init__()
        self.script, self.seen_roles = script, []

    async def invoke_model(self, role, request, *, context):
        self.seen_roles.append((role, request.metadata["deployment_id"]))
        result = await self.script.invoke_model(role, request, context=context)
        self.calls.append((role, request.metadata["deployment_id"]))
        return result.model_copy(
            update={"metadata": {"usage": {"input_tokens": 100, "output_tokens": 50}}}
        )


class FakeExecutions:
    """Platform state edge: which sessions are known executions of which workspace task."""

    def __init__(self, *known):
        self.known = {
            (initiative, session): ("workspace-one", task) for initiative, session, task in known
        }

    def task_for(self, initiative_id, execution_id):
        return self.known.get((initiative_id, execution_id))


class HostWorld:
    def __init__(
        self,
        capability,
        replies=(),
        *,
        deployments=None,
        permissions=None,
        extra=None,
        executions=True,
        clock_now=None,
    ):
        self.gov = GovWorld(deployments=deployments or DEPLOYMENTS)
        kwargs = {} if permissions is None else {"permissions": permissions}
        self.runtime = GovernedRuntime(profiles=(self.gov.profile,), **kwargs)
        # The authorization policy the deployment resolves roles with: may this role run agents?
        resolver = self.runtime.world.resolver
        resolver._roles = RolePolicy(
            tuple(
                RoleGrant(
                    grant.role,
                    capabilities=frozenset(Capability),
                    tool_permissions=grant.tool_permissions,
                    admin_permissions=grant.admin_permissions,
                )
                for grant in resolver._roles.grants
            )
        )
        self.script = ScriptedModel(*replies)
        self.provider = Answering(self.script)
        self.checks = InMemoryCheckRecordStore()
        self.provider_claims = DeterministicTestProvider(
            provider=USER.provider, validated_claims={"sub": USER.subject_id}
        )
        self.metric_sink, self.span_sink = [], []
        self.config = CapabilityHostConfig(
            capability=capability,
            public_url="https://capability-host.example.invalid/a2a",
            resource_environment="dev",
            max_invocation_seconds=300,
        )
        settings = InitiativeCapabilitySettings(
            initiative_id=INITIATIVE,
            environment_class="non_production",
            capabilities={c: CapabilityPolicy() for c in Capability},
        )
        from ai_dlc.application.observability.metrics import (
            Fanout,
            InMemoryMetricSink,
            Metrics,
            MetricsTelemetry,
        )
        from ai_dlc.application.observability.tracing import (
            InMemorySpanSink,
            Tracer,
            TracingTelemetry,
        )

        self.spans, self.metrics = InMemorySpanSink(), InMemoryMetricSink()
        self.telemetry = Fanout(
            MetricsTelemetry(Metrics(self.metrics)), TracingTelemetry(Tracer(self.spans))
        )
        self.dependencies = dict(
            authentication=AuthenticationService(self.provider_claims),
            contexts=self.runtime.world.resolver,
            settings=StaticCapabilitySettings((settings,)),
            model_client=self.gov.client(self.provider),
            model_registry=self.gov.reg.reader,
            idempotency_store=InMemoryIdempotencyStore(),
            gateway_runtime=self.runtime.world.runtime,
            knowledge=self.runtime.knowledge,
            check_records=self.checks,
            executions=FakeExecutions((INITIATIVE, "exec-1", "task-one")) if executions else None,
            telemetry=self.telemetry,
            clock=lambda: datetime.now(UTC),
        )
        self.dependencies.update(extra or {})
        self.host = None

    def build(self, **overrides):
        self.dependencies.update(overrides)
        deps = CapabilityHostDependencies(**self.dependencies)
        self.host = CapabilityHost(self.config, deps)
        return self.host

    # -- the wire ------------------------------------------------------------------------------

    def request(self, input, *, session="exec-1", initiative=INITIATIVE, deadline=None,
                extra_metadata=None):  # fmt: skip
        lineage = {
            "parent_task_id": "parent-1",
            "initiative_id": initiative,
            "request_id": "req-1",
            "correlation_id": "corr-1",
            "trace_id": "trace-1",
            "session_id": session,
            "deadline": deadline.isoformat() if deadline else None,
            **(extra_metadata or {}),
        }
        wire = SendMessageRequest(
            message=Message(
                message_id="msg-1",
                context_id=session,
                role=Role.ROLE_USER,
                reference_task_ids=["parent-1"],
                parts=[Part(data=json_format.ParseDict({"input": input}, Value()))],
            ),
            metadata=json_format.ParseDict({"ai_dlc": lineage}, Struct()),
        )
        return {
            "jsonrpc": "2.0",
            "id": "1",
            "method": "SendMessage",
            "params": json_format.MessageToDict(wire),
        }

    async def post(self, body, *, token="valid-token", path="/a2a"):
        transport = httpx.ASGITransport(app=self.host.app)
        headers = {"authorization": f"Bearer {token}"} if token else {}
        async with httpx.AsyncClient(transport=transport, base_url="http://host.test") as client:
            return await client.post(path, content=json.dumps(body), headers=headers)

    @staticmethod
    def result(response):
        """The harness ``ExecutionResult`` carried in the terminal A2A task."""
        payload = response.json()["result"]
        task = payload.get("task", payload)
        part = task["artifacts"][0]["parts"][0]["data"]
        return task["status"]["state"], part


def investigation_input(**fields):
    return {"objective": "why is confirmation slow?", **fields}


def search_replies():
    return [
        json.dumps(
            {
                "action": "tool",
                "tool": "knowledge_search",
                "arguments": {"source": "architecture", "query": "confirmation"},
            }
        ),
        final_step(
            findings=[
                {
                    "finding_id": "f1",
                    "statement": "Confirmations call the email provider.",
                    "confidence": "medium",
                    "evidence_ids": ["ev-1"],
                }
            ]
        ),
    ]


__all__ = ["HostWorld", "INITIATIVE", "search_replies", "investigation_input", "timedelta"]
