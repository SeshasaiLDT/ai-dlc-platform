"""Run the workloads and write a report.

    PYTHONPATH=src:tests python -m performance --output report.json            # local doubles
    PYTHONPATH=src:tests python -m performance --target staging --url https://console.example \\
        --initiative travel-platform --tasks 20 --output staging-report.json

The staging target sends real requests that start real agent work and model calls. Run it only
with authorization for that environment. It reads a signed-in user's access token from the
AIDLC_LOAD_TOKEN environment variable and never writes it anywhere.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .slo import evaluate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m performance", description=__doc__)
    parser.add_argument("--target", choices=("local", "staging"), default="local")
    parser.add_argument("--only", action="append", default=[], help="run only this workload")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--url", help="console origin of the deployed environment (staging)")
    parser.add_argument("--initiative", help="initiative the token's user is a member of")
    parser.add_argument("--tasks", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--build", default="unknown", help="deployed build identity")
    args = parser.parse_args(argv)

    if args.target == "staging":
        from .staging import run_staging

        token = os.environ.get("AIDLC_LOAD_TOKEN")
        if not (args.url and args.initiative and token):
            parser.error("staging needs --url, --initiative and AIDLC_LOAD_TOKEN")
        results = run_staging(args.url, args.initiative, token, args.tasks, args.concurrency)
        measured_on = {"url_host": args.url.split("//")[-1].split("/")[0], "build": args.build}
        doubles = "none: every request reached the deployed environment"
    else:
        from .workloads import run_all

        with tempfile.TemporaryDirectory() as directory:
            results = run_all(Path(directory), tuple(args.only))
        measured_on = {"python": platform.python_version(), "machine": platform.machine()}
        doubles = (
            "DynamoDB, S3, Secrets Manager, Bedrock (model and embeddings), PostgreSQL and the "
            "network between components are in-process stand-ins"
        )

    rows = evaluate(results, args.target)
    report = {
        "target": args.target,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "measured_on": measured_on,
        "doubles": doubles,
        "objectives": rows,
        "results": results,
    }
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(text + "\n")
    for row in rows:
        mark = {True: "ok  ", False: "FAIL", None: "n/a "}[row["met"]]
        name = f"{row['objective']}.{row['measure']}"
        print(f"{mark} {name}: {row['observed']} (limit {row['threshold']})")
    return 1 if any(row["met"] is False for row in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
