"""AIDLC-63: artifact and evidence registry over the real DynamoDB and S3 adapters.

Authorization, initiative registry, resource bindings, workspace service and both adapters
are real; only the AWS clients are local doubles.
"""

import asyncio
import base64
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from support.operational import (
    ADMIN,
    ANALYST,
    BOTH,
    OUTSIDER,
    OWNER,
    PEER,
    TABLE,
    VIEWER,
    OperationalWorld,
)
from test_gateway import A, B

from ai_dlc.adapters.artifacts.dynamodb import DynamoDbArtifactRepository
from ai_dlc.adapters.artifacts.s3 import S3ArtifactBodyStore
from ai_dlc.adapters.orchestrator.host import Dependencies, RuntimeApp
from ai_dlc.adapters.resource_bindings.in_memory import (
    InMemoryBindingEventSink,
    InMemoryResourceBindingRepository,
)
from ai_dlc.adapters.s3.local import LocalS3Client
from ai_dlc.adapters.workspace.dynamodb import DynamoDbWorkspaceRepository
from ai_dlc.application.artifacts.models import ArtifactRecord, Predecessor, Producer
from ai_dlc.application.artifacts.ports import ArtifactError
from ai_dlc.application.artifacts.service import (
    MAX_ARTIFACT_BYTES,
    ArtifactRef,
    ArtifactService,
    PublishArtifact,
    PublishStepOutput,
    ReconcileArtifacts,
)
from ai_dlc.application.authorization import RoleGrant, RolePolicy
from ai_dlc.application.resource_bindings.models import (
    ArtifactStoreBinding,
    ResourceBindingKey,
    ResourceType,
)
from ai_dlc.application.resource_bindings.registry import ResourceBindingRegistry
from ai_dlc.application.workspace.service import (
    CreateTask,
    CreateWorkspace,
    ListTaskItems,
    ListWorkspaceItems,
    WorkspaceService,
)
from ai_dlc.domain.identity import (
    AdminPermission,
    Capability,
    InitiativeMembership,
    Principal,
    Role,
    ToolPermission,
)

AID, BID = A.initiative.id, B.initiative.id
BUCKET, STORE = "physical-artifact-bucket", "deliverables"


def with_store(profile):
    document = profile.model_dump(mode="json")
    document["artifacts"] = {"stores": [{"id": STORE}]}
    return type(profile).model_validate(document)


def bindings_for(*initiatives):
    registry = ResourceBindingRegistry(
        InMemoryResourceBindingRepository(),
        InMemoryBindingEventSink(),
        environments=frozenset({"runtime"}),
    )
    for initiative in initiatives:
        registry.register(
            store_key(initiative),
            ArtifactStoreBinding("artifact-bucket", f"{initiative}/outputs"),
            correlation_id="setup",
        )
    return registry


def store_key(initiative):
    return ResourceBindingKey("runtime", initiative, ResourceType.ARTIFACT_STORE, STORE)


def encoded(body: bytes) -> str:
    return base64.b64encode(body).decode()


class World(OperationalWorld):
    def __init__(self):
        super().__init__(profiles=(with_store(A), with_store(B)))
        self.s3 = LocalS3Client(BUCKET)
        self.bindings = bindings_for(AID, BID)
        self.workspaces = WorkspaceService(
            self.contexts,
            self.authorization,
            DynamoDbWorkspaceRepository(self.client, TABLE),
            clock=self.clock,
        )
        self.artifacts = self.service()

    def service(self, buckets=None):
        return ArtifactService(
            self.workspaces,
            DynamoDbArtifactRepository(self.client, TABLE),
            S3ArtifactBodyStore(self.s3, buckets or {"artifact-bucket": BUCKET}),
            self.bindings,
            clock=self.clock,
        )

    def workspace(self, principal=OWNER, *, initiative=AID, visibility="private"):
        created = self.workspaces.create(
            CreateWorkspace(initiative_id=initiative, name="W", visibility=visibility), principal
        )
        return {"initiative_id": initiative, "workspace_id": created.workspace_id}

    def publish(self, where, principal=OWNER, *, body=b"# design", kind="design", **fields):
        request = PublishArtifact(
            **where,
            kind=kind,
            title=fields.pop("title", "Checkout design"),
            media_type=fields.pop("media_type", "text/markdown"),
            store_id=fields.pop("store_id", STORE),
            body_base64=encoded(body),
            **fields,
        )
        return self.artifacts.publish(request, principal).artifact

    def ref(self, artifact, initiative=None):
        return ArtifactRef(
            initiative_id=initiative or artifact.initiative_id, artifact_id=artifact.artifact_id
        )

    def items(self, entity):
        table = self.client._tables[TABLE]["items"]
        return [item for item in table.values() if item["entity"]["S"] == entity]


def code(call):
    with pytest.raises(ArtifactError) as error:
        call()
    return error.value.code


def test_publish_stores_immutable_body_in_s3_and_only_metadata_in_dynamodb():
    w = World()
    where = w.workspace()
    task = w.workspaces.create_task(CreateTask(**where, title="Design checkout"), OWNER)
    body = b"# Checkout design\n" + b"x" * 2000
    artifact = w.publish(where, body=body, task_id=task.task_id)
    digest = hashlib.sha256(body).hexdigest()
    assert (artifact.status, artifact.sha256, artifact.size_bytes) == ("published", digest, 2018)
    assert (artifact.initiative_id, artifact.workspace_id, artifact.task_id) == (
        AID,
        where["workspace_id"],
        task.task_id,
    )
    assert (artifact.created_by, artifact.created_provider) == (OWNER.subject_id, "test")
    assert artifact.initiative_revision == 1 and artifact.store_id == STORE
    # Nobody supplied provenance, so none is asserted.
    assert artifact.producer == Producer() and artifact.producer.status == "unavailable"
    assert artifact.model.status == "unavailable" and artifact.evidence == ()

    # The body is one create-only, checksummed object under the bound initiative prefix.
    key = f"{AID}/outputs/{AID}/{artifact.artifact_id}/{digest}"
    assert w.s3.keys(BUCKET) == (key,)
    (put,) = [call for name, call in w.s3.calls if name == "put_object"]
    assert put["IfNoneMatch"] == "*" and put["ContentType"] == "text/markdown"
    assert base64.b64decode(put["ChecksumSHA256"]).hex() == digest
    # DynamoDB holds metadata only, and no physical location.
    stored = json.dumps(list(w.client._tables[TABLE]["items"].values()))
    assert "x" * 100 not in stored and BUCKET not in stored and "artifact-bucket" not in stored
    assert all(key[0].startswith(f"INIT#{AID}#") for key in w.client._tables[TABLE]["items"])

    view = w.artifacts.get(w.ref(artifact), OWNER)
    assert view.artifact == artifact and view.approval is None
    served = w.artifacts.body(w.ref(artifact), OWNER)
    assert base64.b64decode(served.body_base64) == body and served.sha256 == digest
    assert BUCKET not in view.model_dump_json() + served.model_dump_json()

    listed = w.artifacts.list_workspace(ListWorkspaceItems(**where), OWNER)
    assert [link.artifact_id for link in listed.items] == [artifact.artifact_id]
    by_task = w.artifacts.list_task(ListTaskItems(**where, task_id=task.task_id), OWNER)
    assert by_task.items == listed.items and listed.items[0].kind == "design"
    assert not w.artifacts.list_task(ListTaskItems(**where, task_id="other"), OWNER).items


def test_reported_provenance_is_kept_as_a_claim_and_never_as_verified():
    w = World()
    artifact = w.publish(
        w.workspace(),
        kind="analysis",
        reported_agent_id="investigation-agent",
        reported_model_id="some-model",
        evidence=[{"source_id": "JIRA-1", "citation": "ticket text"}],
    )
    assert (artifact.producer.status, artifact.producer.agent_id) == (
        "reported",
        "investigation-agent",
    )
    assert (artifact.model.status, artifact.model.model_id) == ("reported", "some-model")
    assert [(e.status, e.source_id) for e in artifact.evidence] == [("reported", "JIRA-1")]
    # A request cannot claim verification, an owner, a digest or a location.
    for forged in (
        {"producer": {"status": "verified", "agent_id": "a"}},
        {"created_by": "someone"},
        {"sha256": "0" * 64},
        {"bucket": "other"},
        {"evidence": [{"source_id": "x", "status": "verified"}]},
    ):
        with pytest.raises(ValidationError):
            PublishArtifact(
                **w.workspace(),
                kind="analysis",
                title="t",
                media_type="text/plain",
                store_id=STORE,
                body_base64="",
                **forged,
            )
    with pytest.raises(ValidationError):
        Producer(status="verified")  # attribution without an agent is not representable
    with pytest.raises(ValidationError):
        Producer(status="unavailable", agent_id="guessed")


def test_design_implementation_verification_lineage_and_approval():
    w = World()
    where = w.workspace(visibility="initiative")
    design = w.publish(where)
    implements = [{"artifact_id": design.artifact_id, "relation": "implements"}]
    # An implementation result needs an *approved* design.
    assert (
        code(lambda: w.publish(where, kind="implementation_result", predecessors=implements))
        == "design_not_approved"
    )
    assert code(lambda: w.artifacts.approve(w.ref(design), PEER)) == "authorization_failed"
    assert code(lambda: w.artifacts.approve(w.ref(design), VIEWER)) == "authorization_failed"
    approved = w.artifacts.approve(w.ref(design), ADMIN)
    assert (approved.approval.approved_by, approved.approval.sha256) == (
        ADMIN.subject_id,
        design.sha256,
    )
    assert approved.artifact == design  # approval is a separate record; the artifact is unchanged
    assert code(lambda: w.artifacts.approve(w.ref(design), ADMIN)) == "already_approved"

    result = w.publish(where, kind="implementation_result", body=b"diff", predecessors=implements)
    verifies = [{"artifact_id": result.artifact_id, "relation": "verifies"}]
    report = w.publish(where, kind="verification_report", body=b"ok", predecessors=verifies)

    # Relations are typed: wrong kinds on either end are refused.
    for kind, predecessors in (
        ("verification_report", [{"artifact_id": design.artifact_id, "relation": "verifies"}]),
        ("report", implements),
        ("implementation_result", [{"artifact_id": result.artifact_id, "relation": "implements"}]),
    ):
        assert code(lambda k=kind, p=predecessors: w.publish(where, kind=k, predecessors=p)) == (
            "lineage_invalid"
        )
    missing = [{"artifact_id": "missing", "relation": "derived_from"}]
    assert code(lambda: w.publish(where, predecessors=missing)) == "predecessor_not_found"
    with pytest.raises(ValidationError):
        w.publish(where, predecessors=[implements[0], implements[0]])

    lineage = w.artifacts.lineage(w.ref(report), PEER)
    assert [v.artifact.artifact_id for v in lineage.ancestors] == [
        result.artifact_id,
        design.artifact_id,
    ]
    assert lineage.ancestors[1].approval == approved.approval
    assert (lineage.withheld, lineage.truncated, lineage.successors) == (0, False, ())
    down = w.artifacts.lineage(w.ref(design), PEER)
    assert [(e.artifact_id, e.relation) for e in down.successors] == [
        (result.artifact_id, "implements")
    ]
    assert len(w.items("artifact_predecessor")) == len(w.items("artifact_successor")) == 2


def test_author_cannot_approve_their_own_artifact():
    w = World()
    w.memberships._records[(OWNER.subject_id, AID)] = InitiativeMembership(
        OWNER.subject_id, AID, (Role.DEVELOPER, Role.INITIATIVE_ADMIN)
    )
    design = w.publish(w.workspace())
    assert code(lambda: w.artifacts.approve(w.ref(design), OWNER)) == "self_approval_denied"
    assert w.artifacts.get(w.ref(design), OWNER).approval is None


def test_access_policy_is_enforced_before_metadata_and_body():
    w = World()
    shared = w.workspace(visibility="initiative")
    private = w.workspace()
    public = w.publish(shared)
    secret = w.publish(shared, body=b"restricted", sensitivity="restricted")
    hidden = w.publish(private, body=b"private")

    assert w.artifacts.get(w.ref(public), VIEWER).artifact == public
    assert w.artifacts.body(w.ref(public), PEER).size_bytes == public.size_bytes
    # Read-only members cannot publish, and nothing is written for the attempt.
    before = (len(w.client.calls), len(w.s3.calls))
    assert code(lambda: w.publish(shared, VIEWER)) == "authorization_failed"
    assert code(lambda: w.publish(shared, PEER)) == "authorization_failed"  # not their workspace
    assert [name for name, _ in w.client.calls[before[0] :] if name != "get_item"] == []
    assert len(w.s3.calls) == before[1]

    # Restricted and private artifacts look exactly like missing ones.
    for artifact in (secret, hidden):
        for principal in (PEER, VIEWER):
            assert code(lambda a=artifact, p=principal: w.artifacts.get(w.ref(a), p)) == (
                "artifact_not_found"
            )
            assert code(lambda a=artifact, p=principal: w.artifacts.body(w.ref(a), p)) == (
                "artifact_not_found"
            )
    assert code(
        lambda: w.artifacts.get(ArtifactRef(initiative_id=AID, artifact_id="nope"), PEER)
    ) == ("artifact_not_found")
    listing = w.artifacts.list_workspace(ListWorkspaceItems(**shared), PEER)
    assert [link.artifact_id for link in listing.items] == [public.artifact_id]
    assert code(lambda: w.artifacts.list_workspace(ListWorkspaceItems(**private), PEER)) == (
        "workspace_not_found"
    )
    # The author and an authorized reviewer can read them; the reviewer's use is audited.
    assert w.artifacts.body(w.ref(secret), OWNER).size_bytes == 10
    decisions = len(w.decisions.events)
    assert w.artifacts.get(w.ref(hidden), ADMIN).artifact == hidden
    assert len(w.decisions.events) == decisions + 1
    assert len(w.artifacts.list_workspace(ListWorkspaceItems(**shared), ADMIN).items) == 2

    # No membership or no artifact permission: refused before any record or object is read.
    before = (len(w.client.calls), len(w.s3.calls))
    for principal in (OUTSIDER, ANALYST, Principal("stranger", "test")):
        for call in (w.artifacts.get, w.artifacts.body, w.artifacts.lineage, w.artifacts.approve):
            assert code(lambda c=call, p=principal: c(w.ref(public), p)) == "authorization_failed"
        assert (
            code(lambda p=principal: w.artifacts.list_workspace(ListWorkspaceItems(**shared), p))
            == "authorization_failed"
        )
    assert (len(w.client.calls), len(w.s3.calls)) == before

    # A restricted ancestor is counted, never described.
    derived = w.publish(shared, kind="report", predecessors=[{"artifact_id": secret.artifact_id}])
    seen = w.artifacts.lineage(w.ref(derived), PEER)
    assert seen.ancestors == () and seen.withheld == 1
    assert w.artifacts.lineage(w.ref(secret), OWNER).successors[0].artifact_id == (
        derived.artifact_id
    )
    # A reader cannot build on an artifact they cannot read.
    theirs = w.workspace(PEER)
    assert (
        code(lambda: w.publish(theirs, PEER, predecessors=[{"artifact_id": secret.artifact_id}]))
        == "predecessor_not_found"
    )


def test_initiatives_are_isolated_in_metadata_and_storage():
    w = World()
    alpha = w.publish(w.workspace(BOTH, visibility="initiative"), BOTH)
    beta_workspace = w.workspace(BOTH, initiative=BID, visibility="initiative")
    beta = w.publish(beta_workspace, BOTH, body=b"beta")
    assert [k.split("/")[0] for k in w.s3.keys(BUCKET)] == [AID, BID]
    # The same ID under the other initiative does not exist, for anyone.
    assert code(lambda: w.artifacts.get(w.ref(alpha, BID), BOTH)) == "artifact_not_found"
    assert code(lambda: w.artifacts.body(w.ref(beta, AID), BOTH)) == "artifact_not_found"
    assert code(lambda: w.artifacts.get(w.ref(alpha), OUTSIDER)) == "authorization_failed"
    assert w.artifacts.get(w.ref(beta), OUTSIDER).artifact == beta
    cross = [{"artifact_id": alpha.artifact_id, "relation": "derived_from"}]
    assert code(lambda: w.publish(beta_workspace, BOTH, predecessors=cross)) == (
        "predecessor_not_found"
    )
    # A workspace of one initiative cannot be addressed through the other.
    mixed = {**beta_workspace, "initiative_id": AID}
    assert code(lambda: w.publish(mixed, BOTH)) == "workspace_not_found"


def test_storage_is_resolved_only_through_the_binding_and_fails_closed():
    w = World()
    where = w.workspace()
    artifact = w.publish(where)
    # A store the Initiative Profile does not declare is refused before any write.
    assert code(lambda: w.publish(where, store_id="elsewhere")) == "authorization_failed"
    # Deployment has no bucket for the alias: nothing is written anywhere.
    unbound = w.service(buckets={"another-alias": BUCKET})
    request = PublishArtifact(
        **where, kind="design", title="t", media_type="text/plain", store_id=STORE,
        body_base64=encoded(b"y"),
    )  # fmt: skip
    assert code(lambda: unbound.publish(request, OWNER)) == "artifact_store_unavailable"
    assert code(lambda: unbound.body(w.ref(artifact), OWNER)) == "artifact_store_unavailable"
    assert len(w.s3.keys(BUCKET)) == 1
    # Disabling the binding stops reads and writes; metadata remains.
    w.bindings.disable(store_key(AID), expected_revision=1, correlation_id="off")
    assert code(lambda: w.artifacts.body(w.ref(artifact), OWNER)) == "authorization_failed"
    assert code(lambda: w.publish(where)) == "authorization_failed"
    assert w.artifacts.get(w.ref(artifact), OWNER).artifact == artifact
    with pytest.raises(ValidationError):
        PublishArtifact(**{**request.model_dump(), "media_type": "../etc"})


def test_invalid_and_oversized_bodies_are_rejected_before_any_write():
    w = World()
    where = w.workspace()
    base = dict(**where, kind="design", title="t", media_type="text/plain", store_id=STORE)
    calls = len(w.client.calls)
    bad = PublishArtifact(**base, body_base64="not base64!")
    assert code(lambda: w.artifacts.publish(bad, OWNER)) == "invalid_body"
    with pytest.raises(ValidationError):
        PublishArtifact(**base, body_base64="A" * 5_600_000)
    assert MAX_ARTIFACT_BYTES == 4 * 1024 * 1024
    assert len(w.client.calls) == calls and not w.s3.calls
    empty = w.artifacts.publish(PublishArtifact(**base, body_base64=""), OWNER).artifact
    assert empty.size_bytes == 0 and w.artifacts.body(w.ref(empty), OWNER).body_base64 == ""


def test_body_write_failure_leaves_no_published_artifact_and_is_abandoned_later():
    w = World()
    where = w.workspace()
    w.s3.fail("put_object")
    assert code(lambda: w.publish(where)) == "artifact_storage_failed"
    (pending,) = [json.loads(item["doc"]["S"]) for item in w.items("artifact")]
    assert pending["status"] == "pending" and not w.s3.keys(BUCKET)
    ref = ArtifactRef(initiative_id=AID, artifact_id=pending["artifact_id"])
    # Metadata without a body is never served or listed.
    assert code(lambda: w.artifacts.get(ref, OWNER)) == "artifact_not_found"
    assert code(lambda: w.artifacts.body(ref, OWNER)) == "artifact_not_found"
    assert not w.artifacts.list_workspace(ListWorkspaceItems(**where), OWNER).items
    assert not w.items("artifact_link")

    sweep = ReconcileArtifacts(initiative_id=AID)
    assert code(lambda: w.artifacts.reconcile(sweep, OWNER)) == "authorization_failed"
    # It may still be in flight: nothing is abandoned inside the grace period.
    assert w.artifacts.reconcile(sweep, ADMIN).skipped == (pending["artifact_id"],)
    w.clock.advance(16 * 60)
    assert w.artifacts.reconcile(sweep, ADMIN).abandoned == (pending["artifact_id"],)
    (abandoned,) = [json.loads(item["doc"]["S"]) for item in w.items("artifact")]
    assert abandoned["status"] == "abandoned"
    assert w.artifacts.reconcile(sweep, ADMIN) == w.artifacts.reconcile(sweep, ADMIN)
    assert not w.artifacts.reconcile(sweep, ADMIN).abandoned
    assert code(lambda: w.artifacts.get(ref, OWNER)) == "artifact_not_found"
    # An abandoned record can never become published.
    record = ArtifactRecord.model_validate(abandoned)
    forged = record.model_copy(
        update={"status": "published", "published_at": w.clock(), "revision": record.revision + 1}
    )
    assert code(lambda: w.artifacts.repository.publish(forged)) == "publish_conflict"


def test_metadata_failure_after_body_write_is_repaired_without_rewriting_the_body():
    w = World()
    where = w.workspace()
    w.client.fail("transact_write_items", "InternalServerError")
    assert code(lambda: w.publish(where, body=b"kept")) == "artifact_storage_failed"
    (pending,) = [json.loads(item["doc"]["S"]) for item in w.items("artifact")]
    assert pending["status"] == "pending" and len(w.s3.keys(BUCKET)) == 1
    ref = ArtifactRef(initiative_id=AID, artifact_id=pending["artifact_id"])
    assert code(lambda: w.artifacts.get(ref, OWNER)) == "artifact_not_found"

    result = w.artifacts.reconcile(ReconcileArtifacts(initiative_id=AID), ADMIN)
    assert result.published == (pending["artifact_id"],)
    repaired = w.artifacts.get(ref, OWNER).artifact
    assert repaired.status == "published" and repaired.sha256 == hashlib.sha256(b"kept").hexdigest()
    assert base64.b64decode(w.artifacts.body(ref, OWNER).body_base64) == b"kept"
    assert len([1 for name, _ in w.s3.calls if name == "put_object"]) == 1
    assert len(w.items("artifact_link")) == 1
    assert not w.artifacts.reconcile(ReconcileArtifacts(initiative_id=AID), ADMIN).published

    # A body that does not match the recorded digest is never published.
    w.client.fail("transact_write_items", "InternalServerError")
    assert code(lambda: w.publish(where, body=b"second")) == "artifact_storage_failed"
    key = [k for k in w.s3.keys(BUCKET) if hashlib.sha256(b"second").hexdigest() in k][0]
    w.s3._buckets[BUCKET][key]["ChecksumSHA256"] = encoded(hashlib.sha256(b"x").digest())
    assert w.artifacts.reconcile(ReconcileArtifacts(initiative_id=AID), ADMIN).published == ()


def test_published_artifacts_are_immutable_and_corruption_is_detected():
    w = World()
    where = w.workspace()
    artifact = w.publish(where, body=b"original")
    repository = w.artifacts.repository
    for name in ("update", "delete", "replace", "put"):
        assert not hasattr(repository, name)
    assert code(lambda: repository.reserve(artifact)) == "conflict"
    pending = artifact.model_copy(update={"status": "pending", "published_at": None})
    assert code(lambda: repository.reserve(pending)) == "conflict"
    again = artifact.model_copy(update={"revision": artifact.revision + 1, "title": "changed"})
    assert code(lambda: repository.publish(again)) == "publish_conflict"
    gone = artifact.model_copy(update={"status": "abandoned", "published_at": None})
    assert code(lambda: repository.abandon(gone)) == "conflict"
    assert w.artifacts.get(w.ref(artifact), OWNER).artifact == artifact

    # The object key is create-only: other bytes cannot replace it through the adapter.
    binding = w.bindings.get(store_key(AID)).details
    key = f"{AID}/{artifact.artifact_id}/{artifact.sha256}"
    assert (
        code(lambda: w.artifacts.bodies.write(binding, key, b"tampered", media_type="text/plain"))
        == "artifact_storage_failed"
    )
    assert base64.b64decode(w.artifacts.body(w.ref(artifact), OWNER).body_base64) == b"original"
    # Bytes altered behind the adapter are detected on read and not served.
    w.s3.corrupt(BUCKET, w.s3.keys(BUCKET)[0], b"tampered")
    assert code(lambda: w.artifacts.body(w.ref(artifact), OWNER)) == "artifact_body_unavailable"
    w.s3.fail("get_object")
    assert code(lambda: w.artifacts.body(w.ref(artifact), OWNER)) == "artifact_body_unavailable"
    w.client.fail("get_item", "ServiceUnavailable")
    assert code(lambda: w.artifacts.get(w.ref(artifact), OWNER)) == "artifact_storage_failed"


def test_predecessor_must_still_be_published_when_the_transaction_commits():
    w = World()
    where = w.workspace()
    w.s3.fail("put_object")
    assert code(lambda: w.publish(where)) == "artifact_storage_failed"
    (pending,) = [json.loads(item["doc"]["S"]) for item in w.items("artifact")]
    # The service refuses a pending predecessor...
    edge = [{"artifact_id": pending["artifact_id"], "relation": "derived_from"}]
    assert code(lambda: w.publish(where, kind="report", predecessors=edge)) == (
        "predecessor_not_found"
    )
    # ...and so does the repository transaction, whatever the caller checked earlier.
    good = w.publish(where, body=b"a")
    record = good.model_copy(
        update={
            "artifact_id": "raced",
            "status": "pending",
            "published_at": None,
            "revision": 1,
            "kind": "report",
            "predecessors": (Predecessor(artifact_id=pending["artifact_id"]),),
        }
    )
    w.artifacts.repository.reserve(record)
    published = ArtifactRecord.model_validate(
        {**record.model_dump(), "status": "published", "published_at": w.clock(), "revision": 2}
    )
    assert code(lambda: w.artifacts.repository.publish(published)) == "publish_conflict"
    assert not [i for i in w.items("artifact_predecessor")]


def test_step_output_is_published_with_platform_recorded_lineage(tmp_path, monkeypatch):
    from test_gateway import USER
    from test_task_execution import STEPS, run
    from test_task_execution import World as ExecutionWorld

    e = ExecutionWorld(tmp_path, monkeypatch)
    contexts, authorization = e.f.planning.contexts, e.f.planning.authorization
    contexts._initiatives.update(AID, with_store(A))  # revision 2 declares the store
    reviewer = Principal("reviewer", "test")
    contexts._memberships._records[(reviewer.subject_id, AID)] = InitiativeMembership(
        reviewer.subject_id, AID, (Role.INITIATIVE_ADMIN,)
    )
    tools = frozenset({ToolPermission.ARTIFACT_READ, ToolPermission.ARTIFACT_WRITE})
    roles = RolePolicy(
        (
            RoleGrant(Role.DEVELOPER, capabilities=frozenset(Capability), tool_permissions=tools),
            RoleGrant(
                Role.INITIATIVE_ADMIN,
                tool_permissions=tools,
                admin_permissions=frozenset({AdminPermission.INITIATIVE_APPROVAL_MANAGE}),
            ),
        )
    )
    contexts._roles = authorization._role_policy = roles
    s3 = LocalS3Client(BUCKET)
    artifacts = ArtifactService(
        e.workspaces,
        DynamoDbArtifactRepository(e.backend.dynamodb, TABLE),
        S3ArtifactBodyStore(s3, {"artifact-bucket": BUCKET}),
        bindings_for(AID),
        recovery=e.tasks.recovery,
        clock=e.f.clock,
    )
    ref = e.task(steps=STEPS, start=False)
    where = ref.model_dump()

    def step_output(step_id, kind="analysis", **fields):
        return PublishStepOutput(
            **where, step_id=step_id, kind=kind, title=f"{step_id} output", store_id=STORE, **fields
        )

    assert code(lambda: artifacts.publish_step_output(step_output("inspect"), USER)) == (
        "execution_required"
    )
    e.tasks.start(ref, USER)
    assert code(lambda: artifacts.publish_step_output(step_output("inspect"), USER)) == (
        "step_not_succeeded"
    )
    done = run(e.tasks.resume(ref, USER))
    assert code(lambda: artifacts.publish_step_output(step_output("nope"), USER)) == (
        "step_not_found"
    )
    step = done.execution["steps"][0]

    artifact = artifacts.publish_step_output(step_output("inspect"), USER).artifact
    # The agent is the one the platform dispatched to; the model is unknown and says so.
    assert (artifact.producer.status, artifact.producer.agent_id) == ("verified", "dynamic")
    assert artifact.producer.capability == "investigation"
    assert artifact.model.status == "unavailable" and artifact.model.model_id is None
    # Citations come from the agent: kept, and labelled as its claim.
    assert [(x.status, x.source_id) for x in artifact.evidence] == [("reported", "source-1")]
    assert artifact.lineage.model_dump() == {
        "execution_id": done.task.execution_id,
        "step_id": "inspect",
        "attempt": 1,
        "trace_id": done.execution["trace_id"],
        "remote_task_id": step["result"]["remote_task_id"],
    }
    assert artifact.initiative_revision == 2 and artifact.task_id == ref.task_id
    body = base64.b64decode(
        artifacts.body(
            ArtifactRef(initiative_id=AID, artifact_id=artifact.artifact_id), USER
        ).body_base64
    )
    assert json.loads(body) == step["result"]["output"]
    # Publishing the same step output again is the same artifact, not a second copy.
    assert artifacts.publish_step_output(step_output("inspect"), USER).artifact == artifact
    assert len(s3.keys(BUCKET)) == 1

    # Design -> approved -> implementation result -> verification report, from step outputs.
    design = artifacts.publish_step_output(step_output("inspect", "design"), USER).artifact
    artifacts.approve(ArtifactRef(initiative_id=AID, artifact_id=design.artifact_id), reviewer)
    implemented = artifacts.publish_step_output(
        step_output(
            "verify",
            "implementation_result",
            predecessors=[{"artifact_id": design.artifact_id, "relation": "implements"}],
        ),
        USER,
    ).artifact
    assert implemented.producer.capability == "verification"
    assert implemented.predecessors[0].artifact_id == design.artifact_id
    # Another member cannot publish someone else's task output.
    peer = Principal("peer-user", "test")
    assert (
        code(lambda: artifacts.publish_step_output(step_output("inspect", "report"), peer))
        == "workspace_not_found"
    )


def test_http_host_serves_the_artifact_operations():
    w = World()
    principal = {"current": OWNER}
    app = RuntimeApp(
        Dependencies(
            SimpleNamespace(authenticate=lambda _: principal["current"]),
            None,
            workspaces=w.workspaces,
            artifacts=w.artifacts,
        )
    )

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://host",
            headers={"Authorization": "Bearer x"},
        ) as client:

            async def post(operation, request):
                response = await client.post(
                    "/invocations", json={"operation": operation, "request": request}
                )
                return response.status_code, response.json()

            _, workspace = await post(
                "workspace.create", {"initiative_id": AID, "name": "W", "visibility": "initiative"}
            )
            where = {"initiative_id": AID, "workspace_id": workspace["workspace_id"]}
            publication = {
                **where, "kind": "design", "title": "Design", "media_type": "text/markdown",
                "store_id": STORE, "body_base64": encoded(b"# d"),
            }  # fmt: skip
            status, published = await post("artifact.publish", publication)
            assert status == 200 and published["artifact"]["status"] == "published"
            ref = {"initiative_id": AID, "artifact_id": published["artifact"]["artifact_id"]}
            assert (await post("artifact.publish", {**publication, "bucket": "b"}))[0] == 400
            assert (await post("artifact.publish", {**publication, "created_by": "x"}))[0] == 400
            status, body = await post("artifact.body", ref)
            assert status == 200 and base64.b64decode(body["body_base64"]) == b"# d"
            assert (await post("artifact.list", where))[1]["items"][0]["artifact_id"] == (
                ref["artifact_id"]
            )
            assert (await post("artifact.approve", ref)) == (403, {"error": "authorization_failed"})
            assert (await post("artifact.get", {**ref, "artifact_id": "missing"})) == (
                404,
                {"error": "artifact_not_found"},
            )
            principal["current"] = ADMIN
            status, approved = await post("artifact.approve", ref)
            assert status == 200 and approved["approval"]["approved_by"] == ADMIN.subject_id
            assert (await post("artifact.lineage", ref))[1]["ancestors"] == []
            assert (await post("artifact.reconcile", {"initiative_id": AID}))[0] == 200
            principal["current"] = OUTSIDER
            assert (await post("artifact.get", ref)) == (403, {"error": "authorization_failed"})

    asyncio.run(scenario())


def test_composition_root_builds_the_registry_only_when_storage_is_configured():
    from ai_dlc.composition.operational import build_operational_state

    w = World()
    common = dict(
        dynamodb_client=w.client, table_name=TABLE, contexts=w.contexts,
        authorization=w.authorization, clock=w.clock,
    )  # fmt: skip
    assert build_operational_state(**common).artifacts is None
    assert build_operational_state(**common, bindings=w.bindings, s3_client=w.s3).artifacts is None
    state = build_operational_state(
        **common, bindings=w.bindings, s3_client=w.s3, artifact_buckets={"artifact-bucket": BUCKET}
    )
    workspace = state.workspaces.create(CreateWorkspace(initiative_id=AID, name="W"), OWNER)
    published = state.artifacts.publish(
        PublishArtifact(
            initiative_id=AID,
            workspace_id=workspace.workspace_id,
            kind="report",
            title="r",
            media_type="text/plain",
            store_id=STORE,
            body_base64=encoded(b"r"),
        ),  # fmt: skip
        OWNER,
    )
    assert w.artifacts.get(w.ref(published.artifact), OWNER).artifact == published.artifact
    with pytest.raises(ArtifactError, match="execution_not_configured"):
        state.artifacts.publish_step_output(
            PublishStepOutput(
                initiative_id=AID,
                workspace_id=workspace.workspace_id,
                task_id="t",
                step_id="s",
                kind="report",
                title="r",
                store_id=STORE,
            ),  # fmt: skip
            OWNER,
        )
