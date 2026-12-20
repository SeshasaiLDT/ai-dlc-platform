"""Keep unattended releases within the permissions of the code-deployment role."""

import json
import sys

RELEASE_TYPES = {
    "aws_bedrockagentcore_agent_runtime",
    "aws_lambda_function",
    "aws_s3_object",
}


def main():
    plan = json.load(sys.stdin)
    blocked = []
    for resource in plan.get("resource_changes", []):
        actions = resource["change"]["actions"]
        if actions in (["no-op"], ["read"]):
            continue
        if actions == ["update"] and resource["type"] in RELEASE_TYPES:
            continue
        blocked.append(resource["address"])
    if blocked:
        print("Infrastructure changes require a reviewed dev apply:", file=sys.stderr)
        for address in blocked:
            print(f"  {address}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
