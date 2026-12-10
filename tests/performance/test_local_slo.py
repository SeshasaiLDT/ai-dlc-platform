"""The local workloads meet the local objectives (AIDLC-89, AIDLC-90).

A regression gate on the platform's own behaviour over doubles. It says nothing about staging
latency or AgentCore scaling; see docs/testing/performance-and-resilience.md.
"""

import json

import pytest

from performance.__main__ import main
from performance.slo import evaluate, load_objectives
from performance.workloads import WORKLOADS, run_all


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    return run_all(tmp_path_factory.mktemp("workloads"))


def test_every_local_objective_is_measured_and_met(results):
    rows = evaluate(results, "local")
    assert rows and {row["objective"] for row in rows} == set(load_objectives("local"))
    unmet = [row for row in rows if row["met"] is not True]
    assert unmet == []


def test_every_objective_has_a_workload_and_a_staging_target():
    local, staging = load_objectives("local"), load_objectives("staging")
    assert set(local) == set(staging) <= set(WORKLOADS)


def test_all_five_agent_hosts_answer_and_unconnected_ones_fail_closed(results):
    hosts = results["all_agent_hosts"]
    assert len(hosts) == 5
    assert {name for name, item in hosts.items() if item["task"] == "completed"} == {
        "investigation", "change_impact", "code_analysis",
    }  # fmt: skip
    for name in ("implementation", "verification"):  # no Git source, no recorded provenance
        assert (hosts[name]["task"], hosts[name]["evidence_items"]) == ("failed", 0)


def test_an_interrupted_step_is_left_uncertain_and_never_sent_again(results):
    resume = results["resume"]
    assert resume["clean_stop_states"] == ["succeeded", "failed"]
    assert resume["lost_environment_states"] == ["succeeded", "uncertain"]
    assert resume["state_after_resume_of_uncertain"] == "waiting"


def test_an_outage_is_reported_as_failure_and_work_recovers_afterwards(results):
    outage = results["dependency_outage"]
    for name in ("model_outage", "database_outage", "secret_denied"):
        assert outage[name] == {"task": "failed", "step": "failed", "evidence": 0}
    assert outage["recovers"] == 1


def test_the_report_states_its_target_and_its_doubles(tmp_path, capsys):
    report = tmp_path / "report.json"
    assert main(["--only", "api_read", "--output", str(report)]) == 0
    written = json.loads(report.read_text())
    assert written["target"] == "local" and "stand-ins" in written["doubles"]
    measured = [row for row in written["objectives"] if row["objective"] == "api_read"]
    assert measured and all(row["met"] for row in measured)
    # Objectives that were not run are reported as not measured, not as passed.
    assert any(row["met"] is None for row in written["objectives"])


def test_the_staging_target_refuses_to_run_without_explicit_inputs(monkeypatch):
    monkeypatch.delenv("AIDLC_LOAD_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        main(["--target", "staging", "--url", "https://console.example"])
