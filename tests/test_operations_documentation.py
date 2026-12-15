"""The Epic 11 documents cite evidence that exists (AIDLC-84, AIDLC-91).

A threat model or tracking matrix that names a test which was renamed or removed is worse than
one with no evidence. These checks keep citations, links and required sections real.
"""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = [
    "docs/architecture/aws-deployment-topology.md",
    "docs/security/threat-model.md",
    "docs/security/secrets-and-credentials.md",
    "docs/security/prompt-injection-defenses.md",
    "docs/operations/staging-deployment.md",
    "docs/operations/runbooks.md",
    "docs/operations/knowledge-ingestion.md",
    "docs/operations/hybrid-retrieval.md",
    "docs/operations/acceptance-tracking.md",
    "docs/testing/performance-and-resilience.md",
    "docs/testing/quality-gates.md",
]
# Written by the operator for one environment and ignored by git.
OPERATOR_FILES = {
    "configs/deployments/staging.yaml",
    "configs/deployments/dev.yaml",
    "infrastructure/terraform/platform/dev.tfvars",
    "infrastructure/terraform/platform/staging.tfvars",
    "scripts/publish-console.sh",  # in the ai-dlc-ui repository
}
TESTS = "\n".join(path.read_text() for path in (ROOT / "tests").rglob("*.py"))
EPIC = ("AIDLC-102", "AIDLC-84", "AIDLC-85", "AIDLC-86", "AIDLC-87", "AIDLC-88", "AIDLC-89",
        "AIDLC-90", "AIDLC-91")  # fmt: skip


def text(name: str) -> str:
    return (ROOT / name).read_text()


@pytest.mark.parametrize("document", DOCUMENTS)
def test_every_cited_test_and_file_exists(document):
    body = text(document)
    for name in set(re.findall(r"\btest_[a-z0-9_]{12,}\b", body)):
        if (ROOT / "tests" / f"{name}.py").exists() or list((ROOT / "tests").rglob(f"{name}.py")):
            continue
        assert f"def {name}" in TESTS, f"{document} cites a test that does not exist: {name}"
    for path in set(
        re.findall(r"`((?:tests|src|infrastructure|scripts|configs|docs|sdk)/[^`*<> ]+)`", body)
    ):
        if path in OPERATOR_FILES:
            continue
        target = ROOT / path.split("::")[0].rstrip("/")
        assert target.exists(), f"{document} cites a path that does not exist: {path}"


@pytest.mark.parametrize("document", DOCUMENTS)
def test_relative_links_resolve(document):
    base = (ROOT / document).parent
    for link in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", text(document)):
        if link.startswith(("http://", "https://")):
            continue
        assert (base / link).exists(), f"{document}: broken link {link}"


def test_the_tracking_matrix_covers_every_ticket_and_claims_no_live_result():
    body = text("docs/operations/acceptance-tracking.md")
    for key in EPIC:
        assert f"## {key} " in body
    assert "Nothing has been provisioned in AWS" in body
    # Every live check and dependency the tables refer to is defined.
    for identifier in set(re.findall(r"\b([LI]-\d)\b", body)):
        assert f"| {identifier} |" in body, identifier
    model = text("docs/security/threat-model.md")
    for decision in set(re.findall(r"\bD-\d\b", body + model)):
        assert f"| {decision} |" in model, decision


def test_the_runbooks_cover_every_required_failure_with_ownership_and_diagnosis():
    body = text("docs/operations/runbooks.md")
    for heading in ("Agent failure", "Model or tool outage", "Auth failure", "Stuck tasks",
                    "Failed deployment", "Data-access incidents"):  # fmt: skip
        section = body.split(f"## {heading}")[1].split("\n## ")[0]
        assert "Diagnose" in section or "Establish what happened" in section, heading
        assert "Recover" in section or "| Action |" in section, heading
        assert "Escalate" in section or "Notify the security contact" in section, heading
    assert "## Ownership and escalation" in body
    # Alarms the runbooks name are alarms the stack creates.
    alarms = text("infrastructure/observability/alarms.json") + text(
        "infrastructure/terraform/platform/observability.tf"
    )
    for alarm in set(re.findall(r"`((?:[A-Z][a-z0-9]+){2,}|aidlc-staging-[a-z0-9-]+)`", body)):
        if alarm.startswith("aidlc-staging-"):
            suffix = alarm.removeprefix("aidlc-staging-")
            known = ("alarms", "platform", "audit", "knowledge", "control-plane")
            assert f"-{suffix}" in alarms or suffix in known, alarm
        elif alarm.endswith(
            ("Failures", "Executions", "Exhausted", "Approvals")
        ) or alarm.startswith(("PlatformFailures", "DependencyFailures")):
            assert f'"{alarm}"' in alarms, alarm


def test_documented_objectives_match_the_slo_file():
    objectives = yaml.safe_load(text("configs/slo/platform-slo.yaml"))["objectives"]
    body = text("docs/testing/performance-and-resilience.md")
    assert f"p95 {objectives['api_read']['staging']['p95_ms']} ms" in body
    assert f"p95 {objectives['api_read']['local']['p95_ms']} ms" in body
    assert "local results only" in body and "No staging measurement exists" in body


def test_every_threat_names_a_residual_risk_and_high_findings_are_listed():
    body = text("docs/security/threat-model.md")
    rows = [line for line in body.splitlines() if re.match(r"\| T-\d\d \|", line)]
    assert len(rows) >= 35
    for row in rows:
        assert len([cell for cell in row.split("|")[1:-1] if cell.strip()]) == 5, row[:40]
    high = {row.split("|")[1].strip() for row in rows if "**High" in row}
    findings = body.split("## High-risk findings")[1].split("## Decisions")[0]
    for threat in high:
        assert threat in findings, threat
