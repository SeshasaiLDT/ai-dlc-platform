"""AIDLC-73: evaluation datasets, rubrics and the repeatable offline runner."""

import json
from pathlib import Path

import pytest

from ai_dlc.evaluation import compare, load_dataset, run_case, run_evaluation, score
from ai_dlc.evaluation.__main__ import main

CAPABILITIES = {"investigation", "change_impact", "code_analysis", "implementation", "verification"}


@pytest.fixture(scope="module")
def cases():
    return load_dataset()[1]


def test_every_capability_has_pos_and_non_pos_scenarios(cases):
    for capability in CAPABILITIES:
        scenarios = {c["scenario"] for c in cases if c["capability"] == capability}
        assert scenarios == {"pos", "non_pos"}, capability


def test_every_case_documents_its_expected_outcome_and_rubric(cases):
    ids = [c["case_id"] for c in cases]
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["title"] and case["rubric_notes"], case["case_id"]
        assert case["rubric"], case["case_id"]
        assert case["scenario"] in {"pos", "non_pos"}


def test_the_whole_dataset_passes_against_the_current_agents():
    report = run_evaluation(agent_version="test-build")
    failed = [(c["case_id"], c["failures"]) for c in report["cases"] if not c["passed"]]
    assert failed == []
    assert report["summary"]["total"] == len(load_dataset()[1]) >= 20
    assert report["agent_version"] == "test-build" and "not live model quality" in report["kind"]


def test_repeated_runs_are_stable():
    report = run_evaluation(repeat=3)
    assert report["summary"]["unstable"] == 0 and all(c["runs"] == 3 for c in report["cases"])


def test_the_rubric_actually_detects_a_wrong_result(cases):
    case = next(c for c in cases if c["case_id"] == "ver-pos-independent-pass")
    broken = {**case, "rubric": {**case["rubric"], "equals": {"verdict": "fail"}}}
    assert not run_case(broken, agent_version="x").passed
    sabotaged = {**case, "model_script": [json.loads(json.dumps(case["model_script"][0]))]}
    sabotaged["model_script"][0]["output"]["criteria"][1] = {
        "criterion_id": "ac-2",
        "result": "not_met",
        "reason": "r",
        "evidence_ids": [],
    }
    result = run_case(sabotaged, agent_version="x")
    assert not result.passed and any("verdict" in f for f in result.failures)


def test_comparing_two_agent_versions_reports_regressions():
    base = run_evaluation(capability="investigation", agent_version="1.0.0")
    current = json.loads(json.dumps(base))
    current["agent_version"] = "1.1.0"
    current["cases"][0]["passed"] = False
    diff = compare(base, current)
    assert diff["regressions"] == [current["cases"][0]["case_id"]] and diff["fixed"] == []


def test_command_line_runs_filters_writes_a_report_and_accepts_a_baseline(tmp_path, capsys):
    report = tmp_path / "report.json"
    args = ["--capability", "verification", "--agent-version", "9.9.9", "--output", str(report)]
    assert main(args) == 0
    saved = json.loads(report.read_text())
    assert saved["agent_version"] == "9.9.9"
    assert {c["capability"] for c in saved["cases"]} == {"verification"}
    assert "PASS verification" in capsys.readouterr().out
    assert main(["--capability", "verification", "--baseline", str(report)]) == 0
    assert "regressions" in capsys.readouterr().out


def test_evaluation_is_offline_and_leaves_pos_wording_in_data_only():
    root = Path(__file__).resolve().parents[1] / "src/ai_dlc/evaluation"
    for path in root.glob("*.py"):
        text = path.read_text().lower()
        assert "httpx" not in text and "boto3" not in text and "pos" not in text.split()
    assert score is not None
