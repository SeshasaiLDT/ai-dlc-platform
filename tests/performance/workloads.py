"""Workloads against the local composition. Each returns plain measurements.

Everything runs in one process over the doubles in ``support/deployment.py``: API Gateway
events into the Lambda adapter, the control plane, five capability hosts over A2A, and the
Bedrock, pgvector, DynamoDB, S3 and Secrets Manager edges replaced by local stand-ins. Timings
are therefore the platform's own overhead, not a prediction of staging latency.
"""

from __future__ import annotations

import logging
import statistics
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from support.deployment import INITIATIVE, SECRET_NAME, ClientError, StagingWorld, step

_BASE = {"initiative_id": INITIATIVE}


@contextmanager
def quiet():
    """Telemetry goes to stdout in a deployment; keep it out of the measurement and the report."""
    import ai_dlc.deployment.agents as agents
    import ai_dlc.deployment.control_plane as control_plane

    # The second logger reports the tracing library's complaint when a call is cut off mid-way,
    # which the resume workload does on purpose.
    loggers = [logging.getLogger(name) for name in ("ai_dlc.trace", "opentelemetry.context")]
    was, original = [logger.disabled for logger in loggers], control_plane._stdout_line
    control_plane._stdout_line = agents._stdout_line = lambda line: None
    for logger in loggers:
        logger.disabled = True
    try:
        yield
    finally:
        control_plane._stdout_line = agents._stdout_line = original
        for logger, disabled in zip(loggers, was, strict=True):
            logger.disabled = disabled


def percentile(samples: list[float], fraction: float) -> float:
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def summary(samples: list[float]) -> dict:
    return {
        "count": len(samples),
        "p50_ms": round(percentile(samples, 0.50) * 1000, 2),
        "p95_ms": round(percentile(samples, 0.95) * 1000, 2),
        "max_ms": round(max(samples) * 1000, 2),
        "mean_ms": round(statistics.fmean(samples) * 1000, 2),
    }


def timed(world, operation, request, **options):
    started = time.perf_counter()
    status, body = world.call(operation, request, **options)
    return status, body, time.perf_counter() - started


def state(world, ref, **options) -> str:
    return world.call("task.status", ref, **options)[1]["task"]["state"]


def steps(world, ref) -> list[dict]:
    return world.call("task.status", ref)[1]["execution"]["steps"]


def drive(world, environments=1) -> float:
    """Deliver every queued detached event, spread over separate execution environments."""
    events, world.detached[:] = list(world.detached), []
    adapters = [world.environment() for _ in range(environments)]
    failures: list[BaseException] = []

    def work(index: int) -> None:
        for event in events[index::environments]:
            try:
                adapters[index](event)
            except Exception as error:  # the Lambda failure path; state is checked afterwards
                failures.append(error)

    started = time.perf_counter()
    threads = [threading.Thread(target=work, args=(index,)) for index in range(environments)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return time.perf_counter() - started


# -- workloads -------------------------------------------------------------------------------


def api_read(tmp: Path, requests: int = 200) -> dict:
    world = StagingWorld(tmp)
    ref = world.task(step("investigation"))
    samples, errors = [], 0
    for index in range(requests):
        operation, request = (("initiative.list", {}), ("task.status", ref))[index % 2]
        status, _, seconds = timed(world, operation, request)
        samples.append(seconds)
        errors += status != 200
    return {**summary(samples), "error_rate": errors / requests}


def api_accept(tmp: Path, tasks: int = 30) -> dict:
    world = StagingWorld(tmp)
    samples, errors = [], 0
    for _ in range(tasks):
        ref = world.task(step("investigation"))
        status, body, seconds = timed(world, "task.resume", ref)
        samples.append(seconds)
        errors += status != 200 or body["task"]["state"] != "waiting"
    return {
        **summary(samples),
        "error_rate": errors / tasks,
        "model_calls_before_hand_off": len(world.bedrock.prompts),
    }


def task_completion(tmp: Path, tasks: int = 30) -> dict:
    world = StagingWorld(tmp)
    samples, completed = [], 0
    for _ in range(tasks):
        ref = world.task(step("investigation"))
        started = time.perf_counter()
        world.call("task.resume", ref)
        world.run_detached()
        completed += state(world, ref) == "completed"
        samples.append(time.perf_counter() - started)
    return {**summary(samples), "success_rate": completed / tasks}


def concurrency(tmp: Path, tasks: int = 24, environments: int = 4) -> dict:
    world = StagingWorld(tmp)
    refs = [world.task(step("investigation")) for _ in range(tasks)]
    for ref in refs:
        world.call("task.resume", ref)
    elapsed = drive(world, environments)
    completed = leaks = 0
    for ref in refs:
        status = world.call("task.status", ref)[1]
        completed += status["task"]["state"] == "completed"
        result = status["execution"]["steps"][0]["result"] or {}
        lineage = (result.get("output") or {}).get("lineage", {})
        leaks += lineage.get("correlation_id") not in (None, ref["task_id"])
    return {
        "tasks": tasks,
        "environments": environments,
        "elapsed_ms": round(elapsed * 1000, 2),
        "tasks_per_second": round(tasks / elapsed, 1),
        "success_rate": completed / tasks,
        "cross_task_leaks": leaks,
    }


def all_agent_hosts(tmp: Path) -> dict:
    """One task per capability host. Three hosts have no connector yet and must fail closed."""
    world = StagingWorld(tmp, developer_permissions=("git.read", "git.write"))
    inputs = {
        "investigation": {},
        "change_impact": {},
        "code_analysis": {"objective": "map the callers"},
        "implementation": {"objective": "add a retry", "repository_id": "travel-api"},
        "verification": {
            "objective": "verify the change",
            "subject_artifact_id": "a" * 32,
            "acceptance_criteria": [{"criterion_id": "c1", "statement": "it works"}],
        },
    }
    outcome = {}
    for capability, fields in inputs.items():
        ref = world.task(step(capability, **fields))
        started = time.perf_counter()
        world.call("task.resume", ref)
        world.run_detached()
        first = steps(world, ref)[0]
        evidence = ((first.get("result") or {}).get("output") or {}).get("evidence")
        outcome[capability] = {
            "task": state(world, ref),
            "step": first["state"],
            "evidence_items": len(evidence or []),
            "ms": round((time.perf_counter() - started) * 1000, 2),
        }
    return outcome


def agent_failure_isolation(tmp: Path, tasks: int = 8) -> dict:
    """The change-impact agent's model fails on every call; investigation is untouched."""
    world = StagingWorld(tmp)
    original = world.bedrock.converse

    def failing(**call):
        if "impact of a proposed change" in call["messages"][0]["content"][0]["text"]:
            raise ClientError("InternalServerException")
        return original(**call)

    world.bedrock.converse = failing
    good = [world.task(step("investigation")) for _ in range(tasks)]
    bad = [world.task(step("change_impact")) for _ in range(tasks)]
    for ref in [ref for pair in zip(good, bad, strict=True) for ref in pair]:
        world.call("task.resume", ref)
    drive(world, environments=4)
    return {
        "unaffected_success_rate": sum(state(world, r) == "completed" for r in good) / tasks,
        "affected_reported_failed": sum(state(world, r) == "failed" for r in bad) / tasks,
        "affected_false_success": sum(state(world, r) == "completed" for r in bad),
    }


def dependency_slowdown(tmp: Path, delay: float = 0.15, tasks: int = 6) -> dict:
    """A slow model: drives take longer; reads made meanwhile do not."""
    world = StagingWorld(tmp)
    refs = [world.task(step("investigation")) for _ in range(tasks)]
    for ref in refs:
        world.call("task.resume", ref)
    world.bedrock.delay = delay
    reader, samples, done = world.environment(), [], threading.Event()

    def read() -> None:
        while not done.is_set():
            _, _, seconds = timed(world, "task.status", refs[0], adapter=reader)
            samples.append(seconds)
            time.sleep(0.005)

    thread = threading.Thread(target=read)
    thread.start()
    elapsed = drive(world, environments=3)
    done.set()
    thread.join()
    return {
        "injected_delay_ms": delay * 1000,
        "drive_elapsed_ms": round(elapsed * 1000, 2),
        "reads_during_drive": len(samples),
        "read_p95_ms": summary(samples)["p95_ms"],
        "success_rate": sum(state(world, r) == "completed" for r in refs) / tasks,
    }


def dependency_outage(tmp: Path) -> dict:
    """Model, database and secret-store outages, one at a time, then recovery."""
    result = {"false_success": 0, "max_task_ms": 0.0}

    def run(world, label, expect_evidence=False):
        ref = world.task(step("investigation"))
        started = time.perf_counter()
        world.call("task.resume", ref)
        try:
            world.run_detached()
        except RuntimeError:
            pass
        first = steps(world, ref)[0]
        output = (first.get("result") or {}).get("output") or {}
        evidence = len(output.get("evidence") or [])
        result[label] = {"task": state(world, ref), "step": first["state"], "evidence": evidence}
        result["max_task_ms"] = max(
            result["max_task_ms"], round((time.perf_counter() - started) * 1000, 2)
        )
        # A run with a failed dependency must never present findings as if it had evidence.
        if not expect_evidence and (evidence or output.get("findings")):
            result["false_success"] += 1
        return world

    world = StagingWorld(tmp / "model")
    world.bedrock.script = [ClientError("ServiceUnavailableException")] * 12
    run(world, "model_outage")
    world.bedrock.script = []
    run(world, "after_model_recovers", expect_evidence=True)

    world = StagingWorld(tmp / "database")
    connect = world.search._connect

    def refused(secret):
        raise ConnectionError("connection refused")

    world.search._connect = refused
    run(world, "database_outage")
    world.search._connect = connect
    run(world, "after_database_recovers", expect_evidence=True)

    world = StagingWorld(tmp / "secrets")
    world.secrets.denied.add(SECRET_NAME)
    run(world, "secret_denied")
    world.secrets.denied.clear()
    run(world, "after_secret_restored", expect_evidence=True)

    recovered = ("after_model_recovers", "after_database_recovers", "after_secret_restored")
    result["recovers"] = int(
        all(result[k]["task"] == "completed" and result[k]["evidence"] for k in recovered)
    )
    return result


def persistence(tmp: Path, tasks: int = 6) -> dict:
    """Every execution environment is replaced between admission and the drive."""
    world = StagingWorld(tmp)
    refs = [world.task(step("investigation")) for _ in range(tasks)]
    for ref in refs:
        world.call("task.resume", ref)
    world.adapter = world.environment()  # cold start: nothing in memory carries over
    visible = sum(state(world, ref) == "waiting" for ref in refs)
    drive(world, environments=2)
    completed = sum(state(world, ref) == "completed" for ref in refs)
    return {
        "admitted": tasks,
        "visible_after_restart": visible,
        "lost_tasks": tasks - completed,
    }


def cancellation(tmp: Path, tasks: int = 10) -> dict:
    world = StagingWorld(tmp)
    samples, cancelled = [], 0
    before = len(world.bedrock.prompts)
    refs = []
    for _ in range(tasks):
        ref = world.task(step("investigation"))
        world.call("task.resume", ref)  # a drive is already queued when the user cancels
        status, body, seconds = timed(world, "task.cancel", ref)
        samples.append(seconds)
        cancelled += status == 200 and body["task"]["state"] == "cancelled"
        refs.append(ref)
    drive(world, environments=2)
    return {
        "cancel_p95_ms": summary(samples)["p95_ms"],
        "cancelled": cancelled / tasks,
        "model_calls_after_cancel": len(world.bedrock.prompts) - before,
        "still_cancelled_after_drive": sum(state(world, r) == "cancelled" for r in refs) / tasks,
    }


class _EnvironmentLost(BaseException):
    """Stands for the execution environment disappearing mid-call (timeout, crash)."""


def resume(tmp: Path) -> dict:
    """A two-step plan interrupted twice: cleanly between steps, then abruptly inside one."""
    world = StagingWorld(tmp)
    plan = (step("investigation"), step("change_impact", dependencies=["investigation"]))

    # 1. The second agent is unavailable when its step comes due; the plan stops cleanly.
    ref = world.task(*plan)
    world.call("task.resume", ref)
    original = world.bedrock.converse
    calls = {"investigation": 0, "change_impact": 0}

    def counting(**call):
        impact = "impact of a proposed change" in call["messages"][0]["content"][0]["text"]
        calls["change_impact" if impact else "investigation"] += 1
        if impact and calls["fail"]:
            raise ClientError("ThrottlingException")
        return original(**call)

    calls["fail"] = True
    world.bedrock.converse = counting
    world.run_detached()
    after_stop = [item["state"] for item in steps(world, ref)]
    first_step_calls = calls["investigation"]

    # 2. A new task whose second step loses its execution environment mid-call.
    calls["fail"] = False
    lost = world.task(*plan)
    world.call("task.resume", lost)

    def vanishing(**call):
        if "impact of a proposed change" in call["messages"][0]["content"][0]["text"]:
            raise _EnvironmentLost
        return original(**call)

    world.bedrock.converse = vanishing
    try:
        world.run_detached()
    except _EnvironmentLost:
        pass
    world.bedrock.converse = counting
    world.adapter = world.environment()
    uncertain = [item["state"] for item in steps(world, lost)]
    impact_calls = calls["change_impact"]
    world.call("task.resume", lost)
    world.run_detached()
    return {
        "clean_stop_states": after_stop,
        "first_step_model_calls": first_step_calls,
        "repeated_steps": int(calls["investigation"] != first_step_calls),
        "lost_environment_states": uncertain,
        "uncertain_redispatched": calls["change_impact"] - impact_calls,
        "state_after_resume_of_uncertain": state(world, lost),
    }


WORKLOADS = {
    "api_read": api_read,
    "api_accept": api_accept,
    "task_completion": task_completion,
    "concurrency": concurrency,
    "all_agent_hosts": all_agent_hosts,
    "agent_failure_isolation": agent_failure_isolation,
    "dependency_slowdown": dependency_slowdown,
    "dependency_outage": dependency_outage,
    "persistence": persistence,
    "cancellation": cancellation,
    "resume": resume,
}


def run_all(tmp: Path, only: tuple[str, ...] = ()) -> dict:
    results = {}
    with quiet():
        for name, workload in WORKLOADS.items():
            if only and name not in only:
                continue
            results[name] = workload(tmp / name)
    return results
