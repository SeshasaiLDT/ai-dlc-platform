"""Compare workload measurements with the objectives in configs/slo/platform-slo.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml

SLO_FILE = Path(__file__).resolve().parents[2] / "configs/slo/platform-slo.yaml"
# Objective keys that are a ceiling; every other numeric key is an exact requirement or a floor.
_CEILINGS = (
    "_ms",
    "error_rate",
    "false_success",
    "lost_tasks",
    "leaks",
    "repeated",
    "after_cancel",
)
_INPUTS = {"tasks", "environments", "injected_delay_ms"}


def load_objectives(target: str) -> dict[str, dict]:
    document = yaml.safe_load(SLO_FILE.read_text())
    return {name: body[target] for name, body in document["objectives"].items() if target in body}


def evaluate(results: dict, target: str = "local") -> list[dict]:
    """One row per (objective, threshold): the observed value and whether it is met."""
    rows = []
    for name, thresholds in load_objectives(target).items():
        measured = results.get(name)
        for key, limit in thresholds.items():
            if key in _INPUTS:
                continue
            observed = None if measured is None else measured.get(key)
            if observed is None:
                met = None  # not measured in this run: reported, never counted as a pass
            elif key.endswith(_CEILINGS) or "uncertain_redispatched" in key:
                met = observed <= limit
            else:
                met = observed >= limit
            rows.append(
                {"objective": name, "measure": key, "threshold": limit, "observed": observed,
                 "met": met}
            )  # fmt: skip
    return rows
