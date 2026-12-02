"""``python -m ai_dlc.evaluation``: run the offline capability-agent evaluation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .runner import compare, run_evaluation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ai_dlc.evaluation")
    parser.add_argument("--capability", help="only this capability (for example investigation)")
    parser.add_argument("--agent-version", default="1.0.0", help="label recorded in the report")
    parser.add_argument("--repeat", type=int, default=1, help="runs per case; checks stability")
    parser.add_argument("--output", type=Path, help="write the JSON report here")
    parser.add_argument("--baseline", type=Path, help="a previous report; fail on regressions")
    args = parser.parse_args(argv)
    report = run_evaluation(
        capability=args.capability, agent_version=args.agent_version, repeat=args.repeat
    )
    status = 0 if report["summary"]["failed"] == 0 and report["summary"]["unstable"] == 0 else 1
    for item in report["cases"]:
        mark = "PASS" if item["passed"] else "FAIL"
        print(f"{mark} {item['capability']:<14} {item['scenario']:<8} {item['case_id']}")
        for failure in item["failures"]:
            print(f"     - {failure}")
    summary = report["summary"]
    print(
        f"dataset {report['dataset_version']} agent {report['agent_version']}: "
        f"{summary['passed']}/{summary['total']} passed, {summary['unstable']} unstable"
    )
    if args.baseline:
        diff = compare(json.loads(args.baseline.read_text()), report)
        print("comparison with baseline:", json.dumps(diff))
        status = status or (1 if diff["regressions"] else 0)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
