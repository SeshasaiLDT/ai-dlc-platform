"""Review finding 4: the production composition, driven through the real receiving boundary."""

import asyncio
import json
import subprocess

import pytest
from support.capability_checks import IDENTITY, make_record
from support.capability_host import (
    INITIATIVE,
    HostWorld,
    investigation_input,
    search_replies,
)
from support.capability_runtime import chunk

from ai_dlc.application.agent_harness import ModelRole
from ai_dlc.application.authentication import AuthenticationService
from ai_dlc.application.capability_agents.contracts import (
    ImplementationOutput,
    InvestigationOutput,
    VerificationOutput,
)
from ai_dlc.application.review import ModelProvenance
from ai_dlc.composition.capability_agents import HostConfigError
from ai_dlc.domain.identity import Capability


def investigation_world(**kwargs):
    world = HostWorld(Capability.INVESTIGATION, search_replies(), **kwargs)
    world.runtime.store.rows.append(
        chunk(INITIATIVE, "architecture", "Confirmations call the email provider.")
    )
    world.build()
    return world


def test_an_authenticated_request_runs_a_read_capability_through_the_governed_chain():
    world = investigation_world()
    response = asyncio.run(world.post(world.request(investigation_input())))
    assert response.status_code == 200
    state, result = world.result(response)
    assert state == "TASK_STATE_COMPLETED" and result["status"] == "succeeded"
    body = InvestigationOutput.model_validate(result["output"])
    assert body.outcome == "completed"
    assert [e.source_type for e in body.evidence] == ["knowledge"]
    # The model call went through governed routing and was recorded by the governance ledger.
    assert world.provider.seen_roles and world.provider.seen_roles[0][0] == "standard_reasoning"
    assert world.gov.ledger is not None


# -- receiving boundary ------------------------------------------------------------------------


def test_missing_or_invalid_credentials_never_reach_the_agent():
    from ai_dlc.application.authentication import InvalidCredentialsError

    world = investigation_world()
    assert (
        asyncio.run(world.post(world.request(investigation_input()), token=None)).status_code == 401
    )
    world.provider_claims._failure = InvalidCredentialsError()
    refused = asyncio.run(world.post(world.request(investigation_input())))
    assert refused.status_code == 401 and refused.json() == {"error": "authentication_failed"}
    assert world.script.calls == [] and world.provider.seen_roles == []


def test_a_principal_outside_the_initiative_is_refused_before_any_work():
    world = investigation_world()
    world.provider_claims._subject = "stranger"
    response = asyncio.run(world.post(world.request(investigation_input())))
    assert response.status_code == 403 and response.json() == {"error": "authorization_failed"}
    assert world.script.calls == []


def test_an_unknown_initiative_or_execution_is_refused():
    world = investigation_world()
    unknown_initiative = world.request(investigation_input(), initiative="no-such-initiative")
    assert asyncio.run(world.post(unknown_initiative)).status_code == 403
    unknown_execution = world.request(investigation_input(), session="exec-never-started")
    assert asyncio.run(world.post(unknown_execution)).status_code == 403
    assert world.script.calls == []


def test_serialized_permission_hints_are_never_authority():
    from ai_dlc.domain.identity import Principal

    world = investigation_world()
    hints = {
        "tool_permissions": ["git.write", "jira.write"],
        "roles": ["initiative_admin"],
        "principal": {"subject_id": "admin"},
        "capabilities": ["implementation"],
    }
    envelope = {
        "initiative_id": INITIATIVE, "request_id": "r", "correlation_id": "c", "trace_id": "t",
        "session_id": "exec-1",
    }  # fmt: skip
    principal = Principal(world.provider_claims._subject, world.provider_claims._provider)
    plain = world.host.resolver._context(principal, envelope, "task-x")
    hinted = world.host.resolver._context(principal, {**envelope, **hints}, "task-x")
    assert hinted.authorization == plain.authorization and hinted.principal == principal
    # End to end the request is served under the authenticated principal's own grants.
    response = asyncio.run(world.post(world.request(investigation_input(), extra_metadata=hints)))
    assert world.result(response)[0] == "TASK_STATE_COMPLETED"
    # Extra input fields are not tolerated either.
    body = world.request(investigation_input())
    body["params"]["message"]["parts"][0]["data"]["input"]["permissions"] = ["git.write"]
    refused = world.result(asyncio.run(world.post(body)))[1]
    assert refused["status"] == "failed"


def test_malformed_bodies_and_methods_are_rejected_generically():
    world = investigation_world()
    transport = __import__("httpx").ASGITransport(app=world.host.app)

    async def raw(content, path="/a2a", method="POST"):
        import httpx

        async with httpx.AsyncClient(transport=transport, base_url="http://host.test") as client:
            return await client.request(
                method, path, content=content, headers={"authorization": "Bearer t"}
            )

    assert asyncio.run(raw("not json")).status_code == 400
    assert asyncio.run(raw('{"jsonrpc":"2.0","method":"ListTasks","params":{}}')).status_code == 400
    assert asyncio.run(raw("x" * 2_000_000)).status_code == 413
    assert asyncio.run(raw("", "/unknown")).status_code == 404
    assert asyncio.run(raw("", "/ping", "GET")).json() == {"status": "Healthy"}


def test_telemetry_records_the_run_without_prompts_or_content():
    import json

    world = investigation_world()
    asyncio.run(world.post(world.request(investigation_input())))
    events = {s.attributes.get("event") for s in world.spans.spans if s.kind == "event"}
    assert {"capability.investigation.started", "capability.investigation.completed"} <= events
    rendered = json.dumps([s.model_dump(mode="json") for s in world.spans.spans], default=str)
    assert "email provider" not in rendered and "why is confirmation slow" not in rendered
    assert {s.trace_id for s in world.spans.spans} == {"trace-1"}  # lineage joins the caller's


# -- registration and discovery ------------------------------------------------------------


def test_the_manifest_registers_and_is_discoverable_without_orchestrator_changes():
    from jsonschema import Draft202012Validator

    from ai_dlc.adapters.agent_registry.in_memory import InMemoryAgentRegistryRepository
    from ai_dlc.application.agent_registry import AgentRegistry

    world = investigation_world()
    registry = AgentRegistry(InMemoryAgentRegistryRepository())
    registered = world.host.register(registry)
    assert registered.manifest.capabilities == ("investigation",)
    assert registered.manifest.a2a_endpoint == world.config.public_url
    found = [
        item.manifest.agent_id
        for item in registry.discover(required_capabilities=frozenset({"investigation"}))
    ]
    assert found == ["investigation-agent"]
    # The hosted agent accepts what its manifest promises, and the card matches the manifest.
    assert Draft202012Validator(registered.manifest.input_schema).is_valid(investigation_input())
    card = world.host.card
    assert (card.name, card.version) == (
        registered.manifest.name,
        registered.manifest.agent_version,
    )
    assert card.supported_interfaces[0].url == world.config.public_url


def test_configuration_is_strict_and_selects_one_capability():
    import pytest

    from ai_dlc.composition.capability_agents import HostConfigError, load_host_config

    good = {
        "AIDLC_CAPABILITY_CAPABILITY": "verification",
        "AIDLC_CAPABILITY_PUBLIC_URL": "https://host.example.invalid/a2a",
        "AIDLC_CAPABILITY_RESOURCE_ENVIRONMENT": "runtime",
        "UNRELATED": "ignored",
    }
    assert load_host_config(good).capability is Capability.VERIFICATION
    for bad in (
        {**good, "AIDLC_CAPABILITY_TYPO": "x"},
        {**good, "AIDLC_CAPABILITY_CAPABILITY": "deploy"},
        {**good, "AIDLC_CAPABILITY_PUBLIC_URL": "ftp://host"},
        {**good, "AIDLC_CAPABILITY_BIND_PORT": "0"},
        {k: v for k, v in good.items() if k != "AIDLC_CAPABILITY_CAPABILITY"},
    ):
        with pytest.raises(HostConfigError):
            load_host_config(bad)


def test_the_entry_point_builds_the_host_from_environment_and_serves_it():
    import sys
    import types

    from ai_dlc.composition import capability_agents as entry

    world = investigation_world()
    module = types.ModuleType("operator_wiring")
    module.deps = lambda environ: world.host.deps
    sys.modules["operator_wiring"] = module
    served = []
    env = {
        "AIDLC_CAPABILITY_CAPABILITY": "investigation",
        "AIDLC_CAPABILITY_PUBLIC_URL": "https://host.example.invalid/a2a",
        "AIDLC_CAPABILITY_RESOURCE_ENVIRONMENT": "dev",
        "AIDLC_CAPABILITY_DEPENDENCIES": "operator_wiring:deps",
        "AIDLC_CAPABILITY_BIND_PORT": "9001",
    }
    assert entry.main([], env, serve=lambda app, host, port: served.append((host, port))) == 0
    assert served == [("127.0.0.1", 9001)]
    assert entry.main([], {**env, "AIDLC_CAPABILITY_DEPENDENCIES": "missing:x"}, serve=None) == 2
    assert entry.main([], {"AIDLC_CAPABILITY_CAPABILITY": "x"}, serve=None) == 2


def test_missing_capability_specific_dependencies_fail_at_startup_not_at_request_time():
    import pytest

    from ai_dlc.composition.capability_agents import HostConfigError

    world = HostWorld(Capability.IMPLEMENTATION)
    with pytest.raises(HostConfigError, match="workspace_handler"):
        world.build()
    world = HostWorld(Capability.VERIFICATION)
    with pytest.raises(HostConfigError, match="artifacts"):
        world.build()


# -- Implementation through the host: real governed workspace and approval boundary ------------

PATCH = (
    "diff --git a/src/orders/pricing.py b/src/orders/pricing.py\n"
    "--- a/src/orders/pricing.py\n"
    "+++ b/src/orders/pricing.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def total(lines):\n"
    "-    return sum(line.price for line in lines)\n"
    "+    return round(sum(line.price for line in lines), 2)\n"
)


def implementation_world(
    tmp_path, *, gated=False, capability=Capability.IMPLEMENTATION, scripts=None, **build
):
    from support.capability_workspace import WorkspaceRuntime
    from test_local_workspace import USER as LOCAL_USER
    from test_local_workspace import make_profile

    from ai_dlc.adapters.authentication.testing import DeterministicTestProvider
    from ai_dlc.adapters.initiatives.in_memory import (
        InMemoryInitiativeRepository,
        InMemoryRegistryEventSink,
    )
    from ai_dlc.application.gateway.context import GatewayContextResolver
    from ai_dlc.application.initiatives.registry import InitiativeRegistry
    from ai_dlc.application.local_workspace.models import POLICY_OPERATIONS
    from ai_dlc.application.tool_policy import GitOperation, ToolPolicy, ToolPolicyEffect
    from ai_dlc.domain.authorization import RoleGrant, RolePolicy
    from ai_dlc.domain.identity import Role

    profile = make_profile(INITIATIVE, "repo-a", approval=gated)
    policies = tuple(
        ToolPolicy(
            INITIATIVE,
            op,
            ToolPolicyEffect.REQUIRE_APPROVAL
            if gated and op is GitOperation.LOCAL_APPLY_PATCH
            else ToolPolicyEffect.ALLOW,
        )
        for op in POLICY_OPERATIONS.values()
    )
    workspace = WorkspaceRuntime(tmp_path, profiles=(profile,), policies=policies)
    scripts = (
        scripts
        if scripts is not None
        else [
            tool_json("workspace_prepare", repository_id="repo-a"),
            tool_json("workspace_apply_patch", repository_id="repo-a", patch=PATCH),
            tool_json("workspace_build", repository_id="repo-a", build_profile_id="build-one"),
            final_json(changes=[{"path": "src/orders/pricing.py", "summary": "round totals"}]),
        ]
    )
    world = HostWorld(capability, scripts)
    initiatives = InitiativeRegistry(InMemoryInitiativeRepository(), InMemoryRegistryEventSink())
    initiatives.create(profile)
    roles = RolePolicy(
        (
            RoleGrant(
                Role.DEVELOPER,
                capabilities=frozenset(Capability),
                tool_permissions=workspace.world.roles.grants[0].tool_permissions,
            ),
        )
    )
    world.provider_claims = DeterministicTestProvider(
        provider=LOCAL_USER.provider, validated_claims={"sub": LOCAL_USER.subject_id}
    )
    world.build(
        authentication=AuthenticationService(world.provider_claims),
        contexts=GatewayContextResolver(initiatives, workspace.world.memberships, roles),
        workspace_handler=workspace.world.handler,
        **build,
    )
    return world, workspace


def tool_json(name, **arguments):
    return __import__("json").dumps({"action": "tool", "tool": name, "arguments": arguments})


def final_json(**output):
    from support.capability_runtime import final_step

    return final_step(**output)


def workspace_file(tmp_path, name="src/orders/pricing.py"):
    found = list((tmp_path / "workspaces").rglob(name))
    assert len(found) == 1
    return found[0]


def test_implementation_runs_in_the_real_governed_workspace_and_binds_checks(tmp_path):
    world, _ = implementation_world(tmp_path)
    response = asyncio.run(world.post(world.request(implementation_input())))
    state, result = world.result(response)
    assert state == "TASK_STATE_COMPLETED", result
    from ai_dlc.application.capability_agents.contracts import ImplementationOutput

    body = ImplementationOutput.model_validate(result["output"])
    assert body.write_status == "applied_local" and body.workspace_state == "changed"
    assert "round(" in workspace_file(tmp_path).read_text()
    # The build ran against the final content and was recorded by the platform, under the
    # execution the receiving boundary resolved (never one the model or request named).
    assert [(v.kind, v.applies_to_final, v.verified) for v in body.validation] == [
        ("build", True, True)
    ]
    records = world.checks.records
    assert [r.execution_id for r in records.values()] == ["exec-1"]
    assert world.provider.seen_roles[0][0] == "deep_reasoning"  # the catalog role


def test_a_gated_write_is_reported_as_needing_approval_through_the_host(tmp_path):
    from ai_dlc.application.capability_agents.contracts import ImplementationOutput

    world, _ = implementation_world(tmp_path, gated=True)
    state, result = world.result(asyncio.run(world.post(world.request(implementation_input()))))
    body = ImplementationOutput.model_validate(result["output"])
    assert body.write_status == "approval_required" and body.workspace_state == "unchanged"
    assert "round(" not in workspace_file(tmp_path).read_text()


def implementation_input():
    return {"objective": "round totals", "repository_id": "repo-a"}


# -- Verification through the host: real artifacts, trusted check provenance, routed reviewer -----


def verification_world(*, publish=None):
    """Real ArtifactService over shared DynamoDB/S3 doubles, scoped to the governed initiative."""
    from support.operational import OWNER, OperationalWorld
    from test_artifact_registry import BUCKET, TABLE, bindings_for, with_store
    from test_artifact_registry import World as ArtifactWorld

    from ai_dlc.adapters.authentication.testing import DeterministicTestProvider
    from ai_dlc.adapters.s3.local import LocalS3Client
    from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
    from ai_dlc.application.workspace.service import WorkspaceService
    from ai_dlc.domain.identity import InitiativeMembership, Role

    answered = [
        final_json(criteria=[{"criterion_id": "ac-1", "result": "met", "evidence_ids": ["ev-1"]}])
    ]
    world = HostWorld(Capability.VERIFICATION, answered)
    profile = world.gov.profile

    class Artifacts(ArtifactWorld):
        def __init__(self):
            OperationalWorld.__init__(self, profiles=(with_store(profile),))
            self.memberships._records[(OWNER.subject_id, profile.initiative.id)] = (
                InitiativeMembership(OWNER.subject_id, profile.initiative.id, (Role.DEVELOPER,))
            )
            self.s3 = LocalS3Client(BUCKET)
            self.bindings = bindings_for(profile.initiative.id)
            self.workspaces = WorkspaceService(
                self.contexts,
                self.authorization,
                DynamoDbWorkspaceRepository(self.client, TABLE),
                clock=self.clock,
            )
            self.artifacts = self.service()

    artifacts = Artifacts()
    world.artifact_world = artifacts
    world.owner = OWNER
    world.provider_claims = DeterministicTestProvider(
        provider=OWNER.provider, validated_claims={"sub": OWNER.subject_id}
    )
    generator = ModelProvenance.from_registry(
        world.gov.reg.reader.get("gen-a"), role=ModelRole.STANDARD_REASONING, execution_ref="x"
    )

    class Generators:
        async def generator_for(self, subject, context):
            return generator

    world.build(
        authentication=AuthenticationService(world.provider_claims),
        contexts=artifacts.contexts,
        artifacts=artifacts.artifacts,
        generators=Generators(),
    )
    return world, artifacts


def verification_input(artifact_id):
    return {
        "objective": "verify the change",
        "subject_artifact_id": artifact_id,
        "acceptance_criteria": [{"criterion_id": "ac-1", "statement": "It works."}],
    }


def implementation_body(world, records, identity=IDENTITY):
    from support.capability_samples import implementation_output

    validation = [
        {
            "kind": r.kind, "build_profile_id": r.build_profile_id,
            "repository_id": r.repository_id, "status": "passed", "exit_code": 0,
            "content_identity": identity, "applies_to_final": True,
            "record_id": r.record_id, "verified": True,
        }
        for r in records
    ]  # fmt: skip
    return ImplementationOutput.model_validate(
        implementation_output(validation=validation, content_identity=identity)
    ).model_dump(mode="json")


def test_verification_passes_only_on_trusted_checks_and_routes_to_an_independent_reviewer():
    from support.capability_checks import publish_trusted_implementation

    world, artifacts = verification_world()
    records = [make_record(INITIATIVE, kind=k, execution="exec-v") for k in ("build", "test")]
    asyncio.run(world.checks.put_many(tuple(records)))
    published = publish_trusted_implementation(
        artifacts, implementation_body(world, records), "exec-v", initiative=INITIATIVE
    )
    world.build()
    response = asyncio.run(world.post(world.request(verification_input(published.artifact_id))))
    state, result = world.result(response)
    assert state == "TASK_STATE_COMPLETED", result
    body = VerificationOutput.model_validate(result["output"])
    assert body.verdict == "pass" and body.authority == "advisory"
    assert [c.status for c in body.checks] == ["passed", "passed"]
    assert body.reviewer.independent and body.reviewer.deployment_id == "rev-b"
    assert world.provider.seen_roles == [("independent_reviewer", "rev-b")]
    assert body.subject.sha256 == published.sha256 and body.subject.unchanged_during_review


def test_verification_of_an_uploaded_result_cannot_pass_even_with_matching_records():
    world, artifacts = verification_world()
    records = [make_record(INITIATIVE, kind=k, execution="exec-v") for k in ("build", "test")]
    asyncio.run(world.checks.put_many(tuple(records)))
    uploaded = artifacts.publish(
        artifacts.workspace(initiative=INITIATIVE),
        body=json.dumps(implementation_body(world, records)).encode(),
        kind="implementation_result",
        title="Uploaded",
        media_type="application/json",
        reported_agent_id="implementation-agent",
    )
    world.build()
    response = asyncio.run(world.post(world.request(verification_input(uploaded.artifact_id))))
    body = VerificationOutput.model_validate(world.result(response)[1]["output"])
    assert body.verdict == "inconclusive"  # a claimed producer is not a platform observation
    assert all(c.status == "not_run" for c in body.checks)


def test_the_reviewer_is_the_policys_choice_and_never_the_generator():
    world, artifacts = verification_world()
    records = [make_record(INITIATIVE, kind="build", execution="exec-v")]
    asyncio.run(world.checks.put_many(tuple(records)))
    from support.capability_checks import publish_trusted_implementation

    published = publish_trusted_implementation(
        artifacts, implementation_body(world, records), "exec-v", initiative=INITIATIVE
    )
    world.build()
    asyncio.run(world.post(world.request(verification_input(published.artifact_id))))
    assert all(deployment != "gen-a" for _, deployment in world.provider.seen_roles)


# -- Code Analysis through the host: the real governed workspace, read-only ----------------------


def analysis_scripts():
    from support.capability_runtime import tool_step  # noqa: F401  (documents the shared shape)

    return [
        tool_json("workspace_prepare", repository_id="repo-a"),
        tool_json("workspace_list_files", repository_id="repo-a", prefix="src"),
        tool_json("workspace_read_file", repository_id="repo-a", path="src/orders/pricing.py"),
        # Not read-only, and a repository outside the initiative's scope: both must be refused.
        tool_json("workspace_apply_patch", repository_id="repo-a", patch=PATCH),
        tool_json("workspace_build", repository_id="repo-a", build_profile_id="build-one"),
        tool_json("workspace_prepare", repository_id="repo-b"),
        final_json(
            affected_files=[
                {
                    "path": "src/orders/pricing.py",
                    "repository_id": "repo-a",
                    "reason": "defines total()",
                    "evidence_ids": ["ev-3"],
                }
            ]
        ),
    ]


def test_code_analysis_uses_the_real_read_only_workspace_through_the_host(tmp_path):
    from ai_dlc.application.capability_agents.contracts import CodeAnalysisOutput

    world, workspace = implementation_world(
        tmp_path, capability=Capability.CODE_ANALYSIS, scripts=analysis_scripts()
    )
    head = workspace.source_head()
    state, result = world.result(
        asyncio.run(world.post(world.request({"objective": "what does pricing touch"})))
    )
    assert state == "TASK_STATE_COMPLETED", result
    body = CodeAnalysisOutput.model_validate(result["output"])
    assert body.outcome == "completed" and body.read_only is True
    # Grounded in the file the runtime actually read through the governed workspace.
    assert [f.path for f in body.affected_files] == ["src/orders/pricing.py"]
    assert {e.source_type for e in body.evidence} == {"workspace"}
    assert "return sum(line.price" in workspace_file(tmp_path).read_text()
    # The required read tools were discovered; no write, build or cleanup tool was offered.
    prompt = world.script.calls[0][1]
    for tool in ("workspace_prepare", "workspace_list_files", "workspace_read_file"):
        assert tool in prompt
    for tool in ("workspace_apply_patch", "workspace_build", "workspace_commit"):
        assert tool not in prompt
    # Nothing changed, in the task workspace or in the source repository.
    assert "round(" not in workspace_file(tmp_path).read_text()
    assert workspace.source_head() == head
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=workspace_file(tmp_path).parents[2],
        capture_output=True,
        text=True,
    ).stdout
    assert status.strip() == ""
    assert not world.checks.records  # nothing ran, nothing recorded


def test_code_analysis_read_only_boundary_rejects_write_calls_directly():
    from ai_dlc.application.agent_harness import ExecutionResult, ExecutionStatus, Invocation
    from ai_dlc.application.capability_agents.tools import READ_ONLY_WORKSPACE, ReadOnlyToolProvider

    class Inner:
        def __init__(self):
            self.called = []

        async def list_tools(self, *, context):
            return tuple({"name": n} for n in (*READ_ONLY_WORKSPACE, "workspace_apply_patch"))

        async def invoke_tool(self, name, request, *, context):
            self.called.append(name)
            return ExecutionResult(
                status=ExecutionStatus.SUCCEEDED,
                request_id="r",
                correlation_id="c",
                trace_id="t",
                output={},
            )

    class Ctx:
        request_id, correlation_id, trace_id = "r", "c", "t"

    inner = Inner()
    provider = ReadOnlyToolProvider(inner, READ_ONLY_WORKSPACE)

    async def scenario():
        names = {t["name"] for t in await provider.list_tools(context=Ctx())}
        denied = await provider.invoke_tool(
            "workspace_apply_patch", Invocation(input={}), context=Ctx()
        )
        allowed = await provider.invoke_tool(
            "workspace_read_file", Invocation(input={}), context=Ctx()
        )
        return names, denied, allowed

    names, denied, allowed = asyncio.run(scenario())
    assert names == set(READ_ONLY_WORKSPACE)
    assert denied.status is ExecutionStatus.FAILED and denied.error.code == "tool_not_found"
    assert allowed.status is ExecutionStatus.SUCCEEDED
    assert inner.called == ["workspace_read_file"]  # the write never reached the provider


def test_hosted_code_analysis_requires_its_workspace_at_startup():
    world = HostWorld(Capability.CODE_ANALYSIS, [])
    with pytest.raises(HostConfigError, match="workspace_handler"):
        world.build()
