"""AIDLC-72: independent, advisory verification through the governed reviewer model path."""

import asyncio
import json

import pytest
from support.capability_checks import (
    make_record,
    trusted_subject,
    uploaded_subject,
)
from support.capability_runtime import (
    ScriptedModel,
    ScriptedTools,
    final_step,
    invocation,
    make_services,
    settings_for,
    tool_step,
)
from test_model_governance import FakeProvider
from test_model_governance import World as GovWorld

from ai_dlc.application.agent_harness import ExecutionStatus, ModelRole
from ai_dlc.application.capability_agents.artifacts import ArtifactSnapshot
from ai_dlc.application.capability_agents.base import Bound
from ai_dlc.application.capability_agents.checks import InMemoryCheckRecordStore
from ai_dlc.application.capability_agents.contracts import VerificationOutput
from ai_dlc.application.capability_agents.verification import (
    VerificationAgent,
    VerificationExtras,
)
from ai_dlc.application.model_governance import GovernedModelProvider
from ai_dlc.application.review import ModelProvenance, ReviewRequirements
from ai_dlc.domain.identity import ToolPermission

CRITERIA = [
    {"criterion_id": "ac-1", "statement": "Totals are rounded to two decimals"},
    {"criterion_id": "ac-2", "statement": "Existing behaviour is preserved"},
]
VALIDATION = [
    {"kind": "build", "status": "passed", "exit_code": 0},
    {"kind": "test", "status": "passed", "exit_code": 0},
]
REQUIREMENTS = ReviewRequirements(True, False, True, False, False)


STORE = InMemoryCheckRecordStore()


def initiative_id():
    return GovWorld(deployments={}).context.initiative_id


def subject(validation=None, **kw):
    """A genuine implementation result: validation backed by trusted, persisted records."""
    runs = (
        (("build", 0), ("test", 0))
        if validation is None
        else tuple((v["kind"], v["exit_code"]) for v in validation)
    )
    return trusted_subject(STORE, initiative_id(), runs, **kw)


class Artifacts:
    """Serves the subject; later reads may differ to simulate a change during review."""

    def __init__(self, *reads):
        self.reads = list(reads)
        self.count = 0

    async def read(self, artifact_id, context):
        self.count += 1
        item = self.reads[min(self.count - 1, len(self.reads) - 1)]
        return item


class Generators:
    def __init__(self, provenance):
        self.provenance = provenance

    async def generator_for(self, subject, context):
        return self.provenance


class Rig:
    """Each ``run`` gets a fresh governance world, so every run starts with clean accounting."""

    def __init__(self, *, deployments=None, generator="gen-a", requirements=REQUIREMENTS):
        self.deployments = deployments or {
            "gen-a": {"model_family": "fam-a"},
            "rev-b": {
                "provider_id": "prov-b",
                "model_identifier": "m-b",
                "model_family": "fam-b",
            },
        }
        self.generator_id = generator
        self.requirements = requirements
        self.script = None
        self.seen_permissions = []

    def _build(self):
        self.gov = GovWorld(deployments=self.deployments)
        self.generator = (
            ModelProvenance.from_registry(
                self.gov.reg.reader.get(self.generator_id),
                role=ModelRole.STANDARD_REASONING,
                execution_ref="exec-gen",
            )
            if self.generator_id
            else None
        )

    def run(self, replies, *, artifacts=None, input=None, tools=None):
        self._build()
        script = ScriptedModel(*replies)
        self.script = script
        outer = self

        class Provider(FakeProvider):
            async def invoke_model(self, role, request, *, context):
                outer.seen_permissions.append(context.authorization.tool_permissions)
                result = await script.invoke_model(role, request, context=context)
                self.calls.append((role, request.metadata["deployment_id"]))
                return result.model_copy(
                    update={"metadata": {"usage": {"input_tokens": 100, "output_tokens": 50}}}
                )

        self.provider = Provider()
        governed = GovernedModelProvider(
            self.gov.client(self.provider),
            self.gov.reg.reader,
            profile=self.gov.profile,
            initiative_revision=3,
        )
        extras = VerificationExtras(
            artifacts or Artifacts(subject()),
            Generators(self.generator),
            governed,
            self.requirements,
            getattr(self, "recorder", None),
            getattr(self, "extra_checks", STORE),
        )
        services = make_services(
            None,
            None,
            settings=settings_for("travel-platform"),
            bind=lambda context: Bound(
                tools=tools or ScriptedTools(),
                model=governed,
                profile=self.gov.profile,
                initiative_revision=3,
                extras=extras,
            ),
        )
        data = {
            "objective": "verify the change",
            "subject_artifact_id": "impl-1",
            "acceptance_criteria": CRITERIA,
            **(input or {}),
        }
        return asyncio.run(
            VerificationAgent(services).execute(invocation(**data), context=self.gov.context)
        )


def judge(ac1="met", ac2="met", findings=(), **extra):
    results = []
    for cid, result in (("ac-1", ac1), ("ac-2", ac2)):
        item = {"criterion_id": cid, "result": result}
        item["evidence_ids"] = ["ev-1"] if result == "met" else []
        if result != "met":
            item["reason"] = "see subject"
        results.append(item)
    return final_step(criteria=results, findings=list(findings), **extra)


def finding(severity="low", fid="f1"):
    return {
        "finding_id": fid,
        "category": "quality",
        "severity": severity,
        "statement": "something to note",
        "evidence_ids": ["ev-1"],
    }


@pytest.fixture
def rig():
    return Rig()


def test_a_fully_evidenced_review_by_an_independent_reviewer_passes_as_advice(rig):
    out = rig.run([judge()])
    assert out.status is ExecutionStatus.SUCCEEDED
    body = VerificationOutput.model_validate(out.output)
    assert body.verdict == "pass" and body.authority == "advisory"
    assert body.reviewer.deployment_id == "rev-b" and body.reviewer.independent is True
    assert body.subject.sha256 == "b" * 64 and body.subject.unchanged_during_review is True
    assert [(c.kind, c.status) for c in body.checks] == [("build", "passed"), ("test", "passed")]
    assert rig.provider.calls == [("independent_reviewer", "rev-b")]  # never the generator
    assert body.evidence[0].source_type == "artifact"


def test_a_failed_criterion_or_a_serious_finding_means_fail(rig):
    assert (
        VerificationOutput.model_validate(rig.run([judge(ac2="not_met")]).output).verdict == "fail"
    )
    serious = rig.run([judge(findings=[finding("high")])])
    assert VerificationOutput.model_validate(serious.output).verdict == "fail"
    minor = rig.run([judge(findings=[finding("low")])])
    assert VerificationOutput.model_validate(minor.output).verdict == "pass"


def test_an_unevaluable_criterion_is_inconclusive_never_a_pass(rig):
    body = VerificationOutput.model_validate(rig.run([judge(ac2="not_evaluable")]).output)
    assert body.verdict == "inconclusive"


def test_a_failed_recorded_build_or_missing_checks_cannot_pass(rig):
    broken = Artifacts(subject([{"kind": "build", "status": "failed", "exit_code": 2}]))
    assert (
        VerificationOutput.model_validate(rig.run([judge()], artifacts=broken).output).verdict
        == "fail"
    )
    unvalidated = Artifacts(subject([]))
    body = VerificationOutput.model_validate(rig.run([judge()], artifacts=unvalidated).output)
    assert body.verdict == "inconclusive" and body.checks == ()


def test_a_subject_that_changes_during_review_is_not_passed(rig):
    shifting = Artifacts(subject(), subject(sha256="c" * 64))
    body = VerificationOutput.model_validate(rig.run([judge()], artifacts=shifting).output)
    assert body.verdict == "inconclusive" and body.subject.unchanged_during_review is False
    assert any("changed" in u.statement for u in body.uncertainties)


def test_unknown_generator_provenance_fails_closed_without_calling_a_model():
    rig = Rig(generator=None)
    out = rig.run([])
    assert out.error.code == "independence_unverifiable" and rig.script.calls == []


def test_no_independent_deployment_available_fails_closed():
    rig = Rig(deployments={"gen-a": {"model_family": "fam-a"}})
    out = rig.run([judge()])
    assert out.error.code == "independence_unverifiable"
    assert rig.provider.calls == []  # the generator is never used to review itself


def test_same_family_deployments_are_not_independent_reviewers():
    rig = Rig(
        deployments={
            "gen-a": {"model_family": "fam-a"},
            "rev-same": {"model_identifier": "m-2", "model_family": "fam-a", "provider_id": "p2"},
        }
    )
    assert rig.run([judge()]).error.code == "independence_unverifiable"


def test_the_request_cannot_set_the_verdict_or_loosen_independence(rig):
    for claim in ({"verdict": "pass"}, {"independent": True}, {"reviewer_deployment": "gen-a"}):
        assert rig.run([], input=claim).error.code == "invalid_request"
    # a model that tries to state a verdict has its output rejected and repaired
    out = rig.run([judge(verdict="pass"), judge()])
    assert VerificationOutput.model_validate(out.output).iterations.repair_attempts == 1


def test_every_criterion_must_be_addressed(rig):
    partial = final_step(
        criteria=[{"criterion_id": "ac-1", "result": "met", "evidence_ids": ["ev-1"]}]
    )
    body = VerificationOutput.model_validate(rig.run([partial, judge()]).output)
    assert len(body.criteria) == 2 and body.verdict == "pass"
    assert "missing results" in rig.script.calls[1][1]


def test_met_without_evidence_and_invented_evidence_are_rejected(rig):
    uncited = final_step(
        criteria=[
            {"criterion_id": "ac-1", "result": "met", "evidence_ids": []},
            {"criterion_id": "ac-2", "result": "met", "evidence_ids": ["ev-9"]},
        ]
    )
    body = VerificationOutput.model_validate(rig.run([uncited, judge()]).output)
    assert body.iterations.repair_attempts == 1 and body.verdict == "pass"


def test_reviewer_execution_has_no_write_permissions_whatever_the_requester_holds(rig):
    handlers = {"jira_get_issue": lambda args, ctx: {"key": "X-1"}}
    out = rig.run(
        [tool_step("jira_get_issue", project_key="p", issue_key="X-1"), judge()],
        tools=ScriptedTools(handlers),
    )
    assert out.status is ExecutionStatus.SUCCEEDED
    writes = {
        ToolPermission.JIRA_WRITE,
        ToolPermission.GIT_WRITE,
        ToolPermission.SERVICENOW_WRITE,
        ToolPermission.ARTIFACT_WRITE,
    }
    assert rig.seen_permissions and all(not (perms & writes) for perms in rig.seen_permissions)
    offered = rig.script.calls[0][1].split("Available tools:")[1].split("Final output")[0]
    assert "create" not in offered and "workspace" not in offered


def test_the_subject_must_exist_and_hash_to_its_recorded_digest(rig):
    assert rig.run([], artifacts=Artifacts(None)).error.code == "subject_unavailable"
    tampered = Artifacts(subject(content_verified=False))
    assert rig.run([], artifacts=tampered).error.code == "subject_unavailable"


def test_a_verification_is_recorded_through_the_independent_review_service(tmp_path):
    from datetime import UTC, datetime

    from ai_dlc.adapters.review import InMemoryReviewRepository, StaticEvidenceVerifier
    from ai_dlc.application.capability_agents.review_recording import ReviewServiceRecorder
    from ai_dlc.application.review import (
        EvidenceRecord,
        EvidenceType,
        IndependentReviewService,
    )

    rig = Rig()
    rig._build()
    evidence = EvidenceRecord(
        evidence_id="ev-1",
        evidence_type=EvidenceType.TEST_EXECUTION,
        initiative_id="travel-platform",
        artifact_digest="b" * 64,
        source_ref="run-1",
    )
    repository = InMemoryReviewRepository()
    service = IndependentReviewService(
        repository,
        StaticEvidenceVerifier((evidence,)),
        rig.gov.reg.reader,
        clock=lambda: datetime(2026, 12, 1, tzinfo=UTC),
    )
    recorder = ReviewServiceRecorder(service, lambda output, subject: (evidence,))
    rig.recorder = recorder
    out = rig.run([judge()])
    body = VerificationOutput.model_validate(out.output)
    # the review policy decides independence and evidence; the verdict was already computed
    assert body.verdict == "pass"
    assert body.review_record_id is not None and body.review_record_id.startswith("rev-")


# -- Finding 1: validation facts come only from trusted records tied to this subject ----------


def verdict(rig, snapshot, **kw):
    out = rig.run([judge()], artifacts=Artifacts(snapshot), **kw)
    return VerificationOutput.model_validate(out.output)


def test_a_fabricated_uploaded_result_with_passing_checks_cannot_pass(rig):
    claimed = [
        {"kind": "build", "status": "passed", "exit_code": 0},
        {"kind": "test", "status": "passed", "exit_code": 0},
    ]
    body = verdict(rig, uploaded_subject(claimed))
    assert body.verdict == "inconclusive"
    assert all(check.status == "not_run" for check in body.checks)
    # Even claimed provenance fields on a digest-valid upload do not create trust.
    claiming = uploaded_subject(claimed, producer_agent_id="implementation-agent")
    assert verdict(rig, claiming).verdict == "inconclusive"


def test_a_verified_producer_alone_does_not_establish_that_checks_ran(rig):
    records_missing = trusted_subject(STORE, initiative_id(), persist=False, artifact_id="impl-9")
    absent = type(STORE)()  # a store that has none of this subject's records
    rig.extra_checks = absent
    body = verdict(rig, records_missing)
    assert body.verdict == "inconclusive"
    assert all(check.status == "not_run" for check in body.checks)


def test_no_verified_producer_or_lineage_means_unverified(rig):
    for fields in (
        {"producer_status": "reported"},
        {"producer_status": "unavailable"},
        {"lineage_execution_id": None},
        {"producer_capability": "investigation"},
    ):
        body = verdict(rig, subject(**fields))
        assert body.verdict == "inconclusive", fields
        assert all(check.status == "not_run" for check in body.checks), fields


def test_a_record_for_another_execution_or_content_or_profile_is_rejected(rig):
    other_execution = subject(lineage_execution_id="exec-someone-else")
    assert verdict(rig, other_execution).verdict == "inconclusive"
    stale = trusted_subject(STORE, initiative_id(), identity="c" * 64)
    # The reported content is c...; swap the stored record for one that evaluated different content.
    import asyncio as _a

    wrong = make_record(initiative_id(), kind="build", after="d" * 64)
    _a.run(STORE.put_many((wrong,)))
    body = verdict(rig, stale)
    assert body.verdict == "inconclusive"
    assert any("different content" in check.detail for check in body.checks) or all(
        check.status != "passed" for check in body.checks
    )


def test_a_report_that_contradicts_its_record_is_not_trusted(rig):
    # The record says exit 1; the reported result claims the same record passed.
    record = make_record(initiative_id(), kind="build", exit_code=1)
    import asyncio as _a

    _a.run(STORE.put_many((record,)))
    base = subject()
    claimed = json.loads(base.text)
    claimed["validation"] = [dict(claimed["validation"][0], record_id=record.record_id)]
    forged = ArtifactSnapshot(**{**base.__dict__, "text": json.dumps(claimed)})
    body = verdict(rig, forged)
    assert body.verdict != "pass"
    assert all(check.status != "passed" for check in body.checks)


def test_malformed_or_mismatched_subjects_are_not_trusted(rig):
    malformed = subject(text="{not json")
    assert verdict(rig, malformed).verdict == "inconclusive"
    wrong_repository = json.loads(subject().text)
    wrong_repository["repository_id"] = "repo-z"
    snapshot = subject(text=json.dumps(wrong_repository))
    assert verdict(rig, snapshot).verdict == "inconclusive"


def test_checks_for_the_exact_subject_support_a_pass_and_failures_block_one(rig):
    assert verdict(rig, subject()).verdict == "pass"
    failing = subject([{"kind": "test", "status": "failed", "exit_code": 1}])
    assert verdict(rig, failing).verdict == "fail"


def test_an_unavailable_check_store_cannot_yield_a_pass(rig):
    class Broken:
        async def get_many(self, initiative_id, ids):
            raise RuntimeError("check_store_unavailable")

        async def put_many(self, records):
            raise RuntimeError("check_store_unavailable")

    rig.extra_checks = Broken()
    body = verdict(rig, subject())
    assert body.verdict == "inconclusive" and body.authority == "advisory"
    assert any("unavailable" in u.statement for u in body.uncertainties)
