"""The unattended release cannot apply arbitrary Terraform changes."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = ROOT / "scripts/deploy/validate-dev-plan.py"


@pytest.mark.parametrize(
    ("resource_type", "actions", "allowed"),
    [
        ("aws_lambda_function", ["update"], True),
        ("aws_bedrockagentcore_agent_runtime", ["update"], True),
        ("aws_s3_object", ["update"], True),
        ("aws_rds_cluster", ["no-op"], True),
        ("aws_iam_role", ["read"], True),
        ("aws_iam_role_policy", ["update"], False),
        ("aws_lambda_function", ["create"], False),
        ("aws_lambda_function", ["delete", "create"], False),
        ("aws_bedrockagentcore_agent_runtime", ["create", "delete"], False),
        ("aws_s3_object", ["delete"], False),
    ],
)
def test_automatic_deployment_accepts_only_code_release_updates(resource_type, actions, allowed):
    result = subprocess.run(
        [sys.executable, str(VALIDATOR)],
        input=json.dumps(
            {
                "resource_changes": [
                    {
                        "type": resource_type,
                        "address": f"{resource_type}.example",
                        "change": {"actions": actions},
                    }
                ]
            }
        ),
        text=True,
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is allowed


def test_agent_health_policy_keeps_exact_arns_without_deferring_the_policy_data_source():
    source = (ROOT / "infrastructure/terraform/platform/control_plane.tf").read_text()
    document, role_policy = source.split('resource "aws_iam_role_policy" "control_plane"', 1)
    # Terraform defers data sources when a referenced resource changes, even if its ARN is
    # known. Keep the health statement in the directly evaluated role policy expression.
    assert 'sid       = "AgentHealth"' not in document
    assert 'Sid      = "AgentHealth"' in role_policy
    assert 'Action   = "bedrock-agentcore:GetAgentRuntime"' in role_policy
    assert "runtime.agent_runtime_arn" in role_policy
