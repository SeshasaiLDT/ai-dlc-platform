"""AIDLC-67: shared capability-agent contract."""

from datetime import UTC, datetime

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from support.capability_samples import INPUTS, OUTPUTS, SHA, evidence

from ai_dlc.adapters.agent_registry.in_memory import InMemoryAgentRegistryRepository
from ai_dlc.application.agent_registry import AgentRegistry
from ai_dlc.application.capability_agents import (
    CONTRACT_VERSION,
    CONTRACTS,
    capability_manifest,
    input_schema,
    output_schema,
)
from ai_dlc.application.capability_agents.contracts import (
    ChangeImpactOutput,
    CodeAnalysisInput,
    ImplementationOutput,
    InvestigationOutput,
    VerificationOutput,
)
from ai_dlc.domain.identity import Capability

CAPS = list(Capability)


def test_every_capability_has_a_contract_and_a_valid_sample():
    assert set(CONTRACTS) == set(CAPS)
    for capability in CAPS:
        contract = CONTRACTS[capability]
        contract.input_model.model_validate(INPUTS[capability])
        contract.output_model.model_validate(OUTPUTS[capability]())
        assert contract.schema_id == f"capability.{capability.value}.v1"


@pytest.mark.parametrize("capability", CAPS)
def test_samples_validate_against_published_json_schemas(capability):
    assert Draft202012Validator(input_schema(capability)).is_valid(INPUTS[capability])
    model = CONTRACTS[capability].output_model.model_validate(OUTPUTS[capability]())
    assert Draft202012Validator(output_schema(capability)).is_valid(model.model_dump(mode="json"))
    assert not Draft202012Validator(output_schema(capability)).is_valid({"unexpected": True})


@pytest.mark.parametrize("capability", CAPS)
@pytest.mark.parametrize(
    "claim",
    [
        {"initiative_id": "other"},
        {"principal": "admin"},
        {"permissions": ["git.write"]},
        {"endpoint": "https://evil.example.invalid"},
        {"credentials": "secret"},
        {"path": "/etc/passwd"},
        {"environment_class": "production"},
    ],
)
def test_requests_cannot_supply_identity_authority_or_environment(capability, claim):
    payload = {**INPUTS[capability], **claim}
    with pytest.raises(ValidationError):
        CONTRACTS[capability].input_model.model_validate(payload)
    assert not Draft202012Validator(input_schema(capability)).is_valid(payload)


@pytest.mark.parametrize("capability", CAPS)
def test_contract_version_major_is_enforced(capability):
    model = CONTRACTS[capability].input_model
    model.model_validate({**INPUTS[capability], "contract_version": "1.7.2"})
    for bad in ("2.0.0", "0.9.0", "1", "latest"):
        with pytest.raises(ValidationError):
            model.model_validate({**INPUTS[capability], "contract_version": bad})


def test_references_are_logical_ids_not_urls_or_paths():
    from ai_dlc.application.capability_agents.contracts import References

    References(repositories=("repo-a",), jira_issues=("ALPHA-1",))
    for bad in ("https://host/x", "../x", "a/b", "", "x" * 200):
        with pytest.raises(ValidationError):
            References(repositories=(bad,))
    with pytest.raises(ValidationError):
        References(repositories=("repo-a", "repo-a"))


def test_focus_paths_are_validated_repository_relative():
    CodeAnalysisInput(objective="x", focus_paths=("src/app",))
    for bad in ("/etc/passwd", "../x", "a/../b", ".git/config", "a\0b"):
        with pytest.raises(ValidationError):
            CodeAnalysisInput(objective="x", focus_paths=(bad,))


def test_cited_evidence_must_exist_and_partial_needs_a_reason():
    with pytest.raises(ValidationError, match="evidence ledger"):
        InvestigationOutput.model_validate(
            OUTPUTS[Capability.INVESTIGATION](evidence=[evidence(2)])
        )
    with pytest.raises(ValidationError, match="partial_reason"):
        InvestigationOutput.model_validate(OUTPUTS[Capability.INVESTIGATION](outcome="partial"))
    ok = InvestigationOutput.model_validate(
        OUTPUTS[Capability.INVESTIGATION](outcome="partial", partial_reason="tool limit reached")
    )
    assert ok.outcome == "partial"
    with pytest.raises(ValidationError):
        InvestigationOutput.model_validate(
            OUTPUTS[Capability.INVESTIGATION](partial_reason="but completed")
        )


def test_findings_need_evidence_and_ids_are_unique():
    data = OUTPUTS[Capability.INVESTIGATION]()
    data["findings"][0]["evidence_ids"] = []
    with pytest.raises(ValidationError):
        InvestigationOutput.model_validate(data)
    data = OUTPUTS[Capability.INVESTIGATION]()
    data["findings"].append(dict(data["findings"][0]))
    with pytest.raises(ValidationError, match="unique"):
        InvestigationOutput.model_validate(data)


def test_completed_investigation_without_findings_is_rejected_but_insufficient_is_allowed():
    data = OUTPUTS[Capability.INVESTIGATION](findings=[])
    with pytest.raises(ValidationError):
        InvestigationOutput.model_validate(data)
    InvestigationOutput.model_validate({**data, "outcome": "insufficient_evidence"})


def test_change_impact_must_state_every_dimension_and_only_assessed_ones_carry_impacts():
    data = OUTPUTS[Capability.CHANGE_IMPACT]()
    data["coverage"] = data["coverage"][:-1]
    with pytest.raises(ValidationError, match="every impact dimension"):
        ChangeImpactOutput.model_validate(data)
    data = OUTPUTS[Capability.CHANGE_IMPACT]()
    data["impacts"][0]["dimension"] = "data"
    with pytest.raises(ValidationError, match="assessed dimensions"):
        ChangeImpactOutput.model_validate(data)
    data = OUTPUTS[Capability.CHANGE_IMPACT]()
    data["impacts"][0]["evidence_ids"] = []
    with pytest.raises(ValidationError, match="cite evidence"):
        ChangeImpactOutput.model_validate(data)
    data = OUTPUTS[Capability.CHANGE_IMPACT]()
    data["coverage"][0]["reason"] = None
    with pytest.raises(ValidationError, match="say why"):
        ChangeImpactOutput.model_validate(data)


def test_unknown_impact_may_be_reported_without_evidence():
    data = OUTPUTS[Capability.CHANGE_IMPACT]()
    data["impacts"].append(
        {
            "dimension": "api",
            "subject": "billing api",
            "assessment": "no information",
            "severity": "info",
            "support": "unknown",
            "evidence_ids": [],
        }
    )
    assert len(ChangeImpactOutput.model_validate(data).impacts) == 2


def test_code_analysis_output_is_read_only_and_paths_are_safe():
    from ai_dlc.application.capability_agents.contracts import CodeAnalysisOutput

    data = OUTPUTS[Capability.CODE_ANALYSIS]()
    assert CodeAnalysisOutput.model_validate(data).read_only is True
    data["read_only"] = False
    with pytest.raises(ValidationError):
        CodeAnalysisOutput.model_validate(data)
    data = OUTPUTS[Capability.CODE_ANALYSIS]()
    data["affected_files"][0]["path"] = "../escape"
    with pytest.raises(ValidationError):
        CodeAnalysisOutput.model_validate(data)


def test_implementation_output_never_claims_a_remote_push():
    data = OUTPUTS[Capability.IMPLEMENTATION]()
    data["remote_push"] = "performed"
    with pytest.raises(ValidationError):
        ImplementationOutput.model_validate(data)


def test_verification_pass_has_to_be_earned():
    assert VerificationOutput.model_validate(OUTPUTS[Capability.VERIFICATION]()).verdict == "pass"
    cases = {
        "unmet": lambda d: d["criteria"][0].update(result="not_met", reason="fails"),
        "not evaluable": lambda d: d["criteria"][0].update(result="not_evaluable", reason="no"),
        "blocking finding": lambda d: d["findings"].append(
            {
                "finding_id": "x",
                "category": "security",
                "severity": "high",
                "statement": "sqli",
                "evidence_ids": ["ev-1"],
            }
        ),
        "failed check": lambda d: d["checks"].append(
            {"kind": "test", "status": "failed", "detail": "", "evidence_ids": []}
        ),
        "checks not run": lambda d: d["checks"].append(
            {"kind": "test", "status": "not_run", "detail": "", "evidence_ids": []}
        ),
        "subject changed": lambda d: d["subject"].update(unchanged_during_review=False),
        "no subject": lambda d: d.update(subject=None),
        "not independent": lambda d: d["reviewer"].update(independent=False),
        "no reviewer": lambda d: d.update(reviewer=None),
        "no criteria": lambda d: d.update(criteria=[]),
        "partial": lambda d: d.update(outcome="partial", partial_reason="limit"),
    }
    for name, mutate in cases.items():
        data = OUTPUTS[Capability.VERIFICATION]()
        mutate(data)
        with pytest.raises(ValidationError, match="pass requires"):
            VerificationOutput.model_validate(data)
        data["verdict"] = "inconclusive"
        VerificationOutput.model_validate(data), name


def test_met_criterion_needs_evidence_and_unmet_needs_a_reason():
    data = OUTPUTS[Capability.VERIFICATION](verdict="fail")
    data["criteria"][0]["evidence_ids"] = []
    with pytest.raises(ValidationError, match="without cited evidence"):
        VerificationOutput.model_validate(data)
    data = OUTPUTS[Capability.VERIFICATION](verdict="fail")
    data["criteria"][0].update(result="not_met", reason=None)
    with pytest.raises(ValidationError, match="must say why"):
        VerificationOutput.model_validate(data)


def test_verification_verdict_is_advisory_only():
    data = OUTPUTS[Capability.VERIFICATION]()
    data["authority"] = "approved"
    with pytest.raises(ValidationError):
        VerificationOutput.model_validate(data)


def test_unknown_output_fields_are_rejected():
    for capability in CAPS:
        with pytest.raises(ValidationError):
            CONTRACTS[capability].output_model.model_validate(OUTPUTS[capability](approved_by="me"))


def test_evidence_digest_and_ids_are_strict():
    data = OUTPUTS[Capability.INVESTIGATION]()
    data["evidence"][0]["content_sha256"] = "xyz"
    with pytest.raises(ValidationError):
        InvestigationOutput.model_validate(data)
    data = OUTPUTS[Capability.INVESTIGATION]()
    data["evidence"][0]["evidence_id"] = "E1"
    with pytest.raises(ValidationError):
        InvestigationOutput.model_validate(data)
    assert evidence()["content_sha256"] == SHA


@pytest.mark.parametrize("capability", CAPS)
def test_manifest_is_valid_discoverable_and_requests_only_declared_permissions(capability):
    manifest = capability_manifest(
        capability,
        endpoint="https://agent.example.invalid/a2a",
        health={"status": "healthy", "checked_at": datetime.now(UTC)},
    )
    assert manifest.capabilities == (capability.value,)
    assert manifest.agent_id == f"{capability.value.replace('_', '-')}-agent"
    assert manifest.a2a_protocol_version == "1.0" and manifest.a2a_protocol_binding == "JSONRPC"
    assert manifest.permissions == CONTRACTS[capability].permissions
    registry = AgentRegistry(InMemoryAgentRegistryRepository())
    registry.register(manifest)
    found = registry.discover(
        required_capabilities=frozenset({capability.value}),
        allowed_permissions=frozenset(manifest.permissions),
    )
    assert [item.manifest.agent_id for item in found] == [manifest.agent_id]


def test_contract_version_constant_matches_models():
    assert CONTRACT_VERSION == "1.0.0"
    for capability in CAPS:
        assert OUTPUTS[capability]()["contract_version"] == CONTRACT_VERSION
