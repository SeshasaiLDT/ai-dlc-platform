"""The same API workloads over HTTPS against a deployed environment.

Only what a signed-in user can do through the console's API: reads, and one-step investigation
tasks driven to completion. Failure injection (agent loss, dependency outage) cannot be done
from here; those staging exercises are in docs/operations/runbooks.md ("Resilience exercises").
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from .workloads import summary

_TERMINAL = {"completed", "failed", "cancelled", "partial"}


def run_staging(url: str, initiative: str, token: str, tasks: int, concurrency: int) -> dict:
    if not url.startswith("https://"):
        raise ValueError("the staging target must be https")
    client = httpx.Client(
        base_url=url.rstrip("/"), headers={"authorization": f"Bearer {token}"}, timeout=30
    )

    def call(operation: str, request: dict):
        started = time.perf_counter()
        response = client.post("/invocations", json={"operation": operation, "request": request})
        seconds = time.perf_counter() - started
        body = (
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        return response.status_code, body, seconds

    reads, read_errors = [], 0
    for _ in range(50):
        status, _, seconds = call("initiative.list", {})
        reads.append(seconds)
        read_errors += status != 200

    def one_task(index: int) -> dict:
        _, workspace, _ = call(
            "workspace.create", {"initiative_id": initiative, "name": f"load-{index}"}
        )
        base = {"initiative_id": initiative, "workspace_id": workspace["workspace_id"]}
        _, task, _ = call("task.create", {**base, "title": f"Load test {index}"})
        ref = {**base, "task_id": task["task_id"]}
        plan = {
            "step_id": "investigation",
            "capability": "investigation",
            "dependencies": [],
            "invocation": {"input": {"objective": "Summarise how the system is structured."}},
            "expected_output": {"type": "object"},
        }
        call("task.submit_plan", {**ref, "steps": [plan]})
        call("task.start", ref)
        started = time.perf_counter()
        status, _, accept = call("task.resume", ref)
        state, deadline = "unknown", started + 600
        while time.perf_counter() < deadline:
            _, body, _ = call("task.status", ref)
            state = body.get("task", {}).get("state", "unknown")
            if state in _TERMINAL:
                break
            time.sleep(3)
        return {"accept": accept, "accepted": status == 200, "state": state,
                "seconds": time.perf_counter() - started}  # fmt: skip

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        outcomes = list(pool.map(one_task, range(tasks)))
    completed = sum(item["state"] == "completed" for item in outcomes) / tasks
    return {
        "api_read": {**summary(reads), "error_rate": read_errors / len(reads)},
        "api_accept": {
            **summary([item["accept"] for item in outcomes]),
            "error_rate": sum(not item["accepted"] for item in outcomes) / tasks,
        },
        "task_completion": {
            **summary([item["seconds"] for item in outcomes]), "success_rate": completed,
        },
        "concurrency": {"tasks": tasks, "success_rate": completed, "workers": concurrency,
                        "states": sorted({item["state"] for item in outcomes})},
    }  # fmt: skip
