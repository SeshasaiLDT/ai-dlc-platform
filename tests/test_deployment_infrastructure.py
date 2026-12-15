"""The infrastructure definitions agree with the code they deploy (AIDLC-87, AIDLC-88).

Static checks only: no Terraform binary, no Docker, no AWS. ``terraform validate`` and the
image builds run in CI (see .github/workflows/ci.yml); these catch the drift those cannot see,
such as an environment variable the code would reject at start-up.
"""

import importlib
import json
import re
from pathlib import Path

import pytest

from ai_dlc.application.knowledge.models import ChunkMetadata
from ai_dlc.application.resource_bindings import ResourceType
from ai_dlc.application.secrets import SecretRef
from ai_dlc.composition.capability_agents import _ENV_FIELDS, DEPENDENCIES_KEY, load_host_config
from ai_dlc.deployment.agent_entry import resolve_environment
from ai_dlc.deployment.config import DeploymentConfig
from ai_dlc.deployment.ingestion import IngestionConfig, writer_secret_name
from ai_dlc.domain.identity import Capability

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "infrastructure/terraform/platform"
TERRAFORM = {path.name: path.read_text() for path in STACK.glob("*.tf")}
ALL = "\n".join(TERRAFORM.values())


def test_every_deployment_variable_terraform_sets_is_one_the_code_accepts():
    """Configuration is strict: an unknown AIDLC_* variable stops a workload from starting."""
    deploy = set(re.findall(r"AIDLC_DEPLOY_([A-Z_]+)\s*=", ALL))
    host = set(re.findall(r"AIDLC_CAPABILITY_([A-Z_]+)\s*=", ALL))
    assert deploy and deploy <= {name.upper() for name in DeploymentConfig.model_fields}
    assert host and host <= set(_ENV_FIELDS) | {DEPENDENCIES_KEY}
    required = {
        name.upper() for name, field in DeploymentConfig.model_fields.items() if field.is_required()
    }
    for file in ("agents.tf", "control_plane.tf"):
        assert required <= set(re.findall(r"AIDLC_DEPLOY_([A-Z_]+)\s*=", TERRAFORM[file])), file


def test_the_stack_hosts_exactly_the_platforms_capabilities():
    declared = re.search(r"capabilities = \[(.*?)\]", TERRAFORM["versions.tf"]).group(1)
    assert sorted(re.findall(r'"([a-z_]+)"', declared)) == sorted(c.value for c in Capability)


def test_the_agent_environment_terraform_writes_starts_a_host_on_the_agentcore_contract():
    block = TERRAFORM["agents.tf"].split("environment_variables = {")[1].split("\n  }")[0]
    literal = dict(re.findall(r'(AIDLC_CAPABILITY_[A-Z_]+)\s*=\s*"([^"$]*)"', block))
    environ = resolve_environment(
        {
            **literal,
            "AIDLC_CAPABILITY_CAPABILITY": "verification",
            "AIDLC_CAPABILITY_RESOURCE_ENVIRONMENT": "staging",
            "AGENTCORE_RUNTIME_URL": "https://runtime.example/runtimes/x/invocations/",
        }
    )
    config = load_host_config(environ)
    assert (config.bind_host, config.bind_port, config.endpoint_path) == ("0.0.0.0", 9000, "/")
    assert config.public_url == "https://runtime.example/runtimes/x/invocations/"
    assert 'server_protocol = "A2A"' in TERRAFORM["agents.tf"]
    module, _, name = literal["AIDLC_CAPABILITY_DEPENDENCIES"].partition(":")
    assert callable(getattr(importlib.import_module(module), name))


def test_the_agent_entry_never_trusts_a_non_https_runtime_address():
    kept = resolve_environment({"AIDLC_CAPABILITY_PUBLIC_URL": "https://set.example/"})
    assert kept["AIDLC_CAPABILITY_PUBLIC_URL"] == "https://set.example/"
    fallback = resolve_environment(
        {
            "AGENTCORE_RUNTIME_URL": "http://169.254.0.1/",
            "AIDLC_CAPABILITY_CAPABILITY": "code_analysis",
        }
    )
    assert fallback["AIDLC_CAPABILITY_PUBLIC_URL"] == "https://code-analysis.agents.invalid/"


def test_secret_names_in_iam_and_terraform_match_the_names_the_code_derives():
    ref = SecretRef("aidlc", "staging", ResourceType.KNOWLEDGE, "shared-vector")
    assert ref.name == "aidlc/staging/connections/knowledge/shared-vector"
    assert 'secret_path = "${var.secret_prefix}/${var.environment}/connections"' in ALL
    assert 'name                    = "${local.secret_path}/${each.key}"' in TERRAFORM["storage.tf"]
    types = set(re.search(r'contains\(\[(.*?)\], type\)', TERRAFORM["variables.tf"]).group(1)
                .replace('"', "").replace(" ", "").split(","))  # fmt: skip
    assert types <= {item.value.replace("_", "-") for item in ResourceType}


def test_only_agents_can_read_connection_secrets_and_only_under_their_environment():
    assert "secretsmanager:GetSecretValue" in TERRAFORM["agents.tf"]
    assert ":secret:${local.secret_path}/${type}/*" in TERRAFORM["agents.tf"]
    for name, text in TERRAFORM.items():
        if name not in ("agents.tf", "ingestion.tf"):
            assert "secretsmanager:Get" not in text, name
    # The ingestion function reads exactly one secret, and it is not a connection secret.
    ingestion = TERRAFORM["ingestion.tf"]
    assert ingestion.count("secretsmanager:GetSecretValue") == 1
    assert "resources = [aws_secretsmanager_secret.ingestion_writer[0].arn]" in ingestion
    assert "local.secret_path" not in ingestion
    # No wildcard-resource statement in an identity policy grants data access. Statements that
    # name principals are resource policies, where "*" means the one resource they sit on.
    for document in re.findall(r"statement \{(.*?)\n  \}", ALL, re.S):
        if 'resources = ["*"]' in document and "principals {" not in document:
            actions = set(re.findall(r'"([a-z0-9-]+:[A-Z][A-Za-z*]+)"', document))
            assert actions <= {
                "ecr:GetAuthorizationToken", "cloudwatch:PutMetricData", "xray:PutTraceSegments",
                "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets",
                # Lambda's own network interfaces in the VPC: no resource-level permissions.
                "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces",
                "ec2:DescribeSubnets", "ec2:DeleteNetworkInterface",
                "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
            }, actions  # fmt: skip
    # s3:* appears only in Deny; kms:* only in the key policy's delegation to account IAM.
    assert ALL.count('"kms:*"') == 1 and 'sid       = "AccountIamPolicies"' in ALL
    assert not re.search(r'"[a-z0-9-]+:\*"', ALL.replace('"s3:*"', "").replace('"kms:*"', ""))


def test_api_errors_are_not_replaced_by_the_console_page_and_alarms_can_be_delivered():
    edge = TERRAFORM["edge.tf"]
    # A distribution-wide error page would turn the API's 403 and 404 into 200 HTML.
    assert "custom_error_response" not in edge
    default = edge[edge.index("default_cache_behavior") : edge.index("ordered_cache_behavior")]
    assert "aws_cloudfront_function.console_routes.arn" in default
    api = edge[edge.index("ordered_cache_behavior") :]
    assert "function_association" not in api
    # CloudWatch cannot publish to a topic encrypted with the AWS-managed SNS key.
    assert "alias/aws/sns" not in ALL
    assert '"cloudwatch.amazonaws.com"' in TERRAFORM["storage.tf"]


def test_terraform_wraps_each_existing_template_once_and_redefines_nothing():
    stacks = re.findall(r'template_body = file\("\$\{local\.templates\}/([^"]+)"\)', ALL)
    assert sorted(stacks) == [
        "agentcore/gateway.json",
        "dynamodb/operational-state-table.json",
        "observability/alarms.json",
    ]
    for relative in stacks:
        template = json.loads((ROOT / "infrastructure" / relative).read_text())
        assert len(json.dumps(template)) < 51_200  # inline template_body limit
        block = ALL.split(f"/{relative}")[1].split("\n}\n")[0]
        passed = set(re.findall(r"\b([A-Z][A-Za-z]+)\s+=", block.split("parameters")[1]))
        required = {k for k, v in template.get("Parameters", {}).items() if "Default" not in v}
        assert required <= passed, relative
    assert 'resource "aws_dynamodb_table"' not in ALL
    assert 'resource "aws_cloudwatch_dashboard"' not in ALL


def test_nothing_is_public_and_no_account_or_credential_is_written_down():
    assert "publicly_accessible  = false" in TERRAFORM["database.tf"]
    assert TERRAFORM["storage.tf"].count("= true") >= 4  # all four public-access blocks
    assert not re.search(r"\b\d{12}\b", ALL)
    assert not re.search(r"(?i)(password|secret_string)\s*=\s*\"", ALL)
    assert "manage_master_user_password     = true" in TERRAFORM["database.tf"]
    assert 'backend "s3" {}' in TERRAFORM["versions.tf"]
    example = (STACK / "staging.tfvars.example").read_text()
    assert "REPLACE-WITH-12-DIGIT-ACCOUNT-ID" in example


def test_the_schema_has_a_column_for_every_chunk_field_the_adapter_selects():
    sql = (ROOT / "infrastructure/database/knowledge.sql").read_text()
    table = sql.split("CREATE TABLE IF NOT EXISTS knowledge.chunks (")[1].split("\n)")[0]
    columns = set(re.findall(r"^\s{4}([a-z_0-9]+)\s", table, re.M))
    assert set(ChunkMetadata.model_fields) | {"content", "embedding"} <= columns
    assert "GRANT SELECT ON knowledge.chunks TO aidlc_reader" in sql
    assert not re.search(r"GRANT (INSERT|UPDATE|DELETE|ALL)", sql)
    assert "PASSWORD" not in sql


@pytest.mark.parametrize(
    ("dockerfile", "entry"),
    [
        ("agent.Dockerfile", "ai_dlc.deployment.agent_entry"),
        ("control-plane.Dockerfile", "ai_dlc.deployment.lambda_entry"),
        ("ingestion.Dockerfile", "ai_dlc.deployment.ingestion_entry"),
    ],
)
def test_images_start_an_entry_point_that_exists_and_do_not_run_as_root(dockerfile, entry):
    text = (ROOT / "infrastructure/images" / dockerfile).read_text()
    assert entry in text.splitlines()[-1]
    importlib.import_module(entry)
    assert "COPY src" in text and "COPY . " not in text
    if dockerfile == "agent.Dockerfile":
        assert "USER 65532:65532" in text and "EXPOSE 9000" in text
    ignore = (ROOT / ".dockerignore").read_text().splitlines()
    assert ignore[0] == "*"  # allow-list: tests, configs and local state never enter an image


def test_the_deploy_script_cannot_apply_without_a_reviewed_plan_and_confirmation():
    script = (ROOT / "scripts/deploy/platform.sh").read_text()
    assert script.count("tf apply") == 1 and 'tf apply -input=false "$PLAN"' in script
    assert "-auto-approve" not in script
    assert "Type the environment name to apply the reviewed plan" in script
    assert "different account than AIDLC_ACCOUNT_ID" in script
    assert "set -euo pipefail" in script and "set -x" not in script


# -- values AWS validates only at apply time -----------------------------------------------------

#: What S3 accepts in a tag value: letters, digits, spaces and + - = . _ : / @.
_TAG_VALUE = re.compile(r"[A-Za-z0-9 +\-=._:/@]{1,256}")


def test_every_evaluated_bucket_purpose_is_a_valid_s3_tag_value():
    """A comma, an apostrophe or a parenthesis passes `terraform validate` and fails the apply."""
    storage = TERRAFORM["storage.tf"]
    assert "tags          = { Purpose = each.value }" in storage
    block = storage.split("buckets = merge(")[1].split("\n  )")[0]
    aliases = re.search(
        r'variable "artifact_bucket_aliases" \{.*?default\s*=\s*\[(.*?)\]',
        TERRAFORM["variables.tf"],
        re.S,
    ).group(1)
    aliases = [*re.findall(r'"([^"]+)"', aliases), "team-a.reports_2"]
    purposes: dict[str, str] = {}
    for key, value in re.findall(r'^\s+(\w+)\s*=\s*"([^"]*)"\s*$', block, re.M):
        purposes[key] = value
    template = re.search(r'"artifact-\$\{alias\}" => "([^"]*)"', block).group(1)
    assert "${alias}" in template
    for alias in aliases:
        purposes[f"artifact-{alias}"] = template.replace("${alias}", alias)
    purposes["intake"] = re.search(r'\{ intake = "([^"]*)" \}', block).group(1)
    assert {"ui", "payload", "config", "audit", "artifact-artifacts", "intake"} <= set(purposes)
    # Nothing in the block was skipped: every quoted value was evaluated above.
    assert block.count(' = "') + block.count(' => "') == len(purposes) - len(aliases) + 1
    for key, value in purposes.items():
        assert "${" not in value and _TAG_VALUE.fullmatch(value), (key, value)
    for rejected in ("console build, served", "artifact store 'artifacts'", "intake (code)"):
        assert _TAG_VALUE.fullmatch(rejected) is None


def test_the_dashboard_terraform_deploys_gives_every_search_expression_its_own_array():
    """CloudWatch rejects a bare expression object in `metrics`; each row must be an array."""
    template = json.loads((ROOT / "infrastructure/observability/alarms.json").read_text())
    assert 'file("${local.templates}/observability/alarms.json")' in ALL
    (dashboard,) = (
        item for item in template["Resources"].values()
        if item["Type"] == "AWS::CloudWatch::Dashboard"
    )  # fmt: skip
    body = json.loads(dashboard["Properties"]["DashboardBody"]["Fn::Sub"])
    searches = 0
    for widget in body["widgets"]:
        for row in widget["properties"].get("metrics", ()):
            assert isinstance(row, list) and row, widget["properties"].get("title")
            for cell in row:
                if isinstance(cell, dict) and "expression" in cell:
                    assert row == [cell], "one expression object per row"
                    searches += "SEARCH(" in cell["expression"]
    assert searches >= 5
    assert '"metrics":[{' not in dashboard["Properties"]["DashboardBody"]["Fn::Sub"]
    standalone = json.loads((ROOT / "infrastructure/observability/dashboard.json").read_text())
    assert standalone == body


# -- knowledge ingestion -------------------------------------------------------------------------


def test_the_ingestion_environment_terraform_writes_is_one_the_function_accepts():
    ingestion = TERRAFORM["ingestion.tf"]
    written = set(re.findall(r"AIDLC_INGEST_([A-Z_]+)\s*=", ingestion))
    fields = {name.upper() for name in IngestionConfig.model_fields}
    required = {
        name.upper() for name, field in IngestionConfig.model_fields.items() if field.is_required()
    }
    assert required <= written <= fields
    assert not re.findall(r"AIDLC_INGEST_", ALL.replace(ingestion, ""))
    assert "AIDLC_INGEST_ROUTES              = jsonencode(var.ingestion_routes)" in ingestion
    # The model and space the brief names are the defaults, in code and in Terraform.
    assert IngestionConfig.model_fields["embedding_model_id"].default == "cohere.embed-v4:0"
    assert IngestionConfig.model_fields["embedding_profile"].default == "cohere-embed-v4-1024"
    variables = TERRAFORM["variables.tf"]
    assert 'default     = "cohere.embed-v4:0"' in variables
    assert 'default     = "cohere-embed-v4-1024"' in variables


def test_the_writer_secret_is_named_as_the_code_derives_it_and_agents_cannot_read_it():
    ingestion = TERRAFORM["ingestion.tf"]
    assert (
        'ingestion_writer_secret = "${var.secret_prefix}/${var.environment}/ingestion/'
        'knowledge-writer/${var.ingestion_connection_alias}"'
    ) in ingestion
    name = writer_secret_name("aidlc", "dev", "shared-vector")
    assert name == "aidlc/dev/ingestion/knowledge-writer/shared-vector"
    # Agent roles read only ".../connections/<type>/*": the writer secret is outside it.
    agent_scope = SecretRef("aidlc", "dev", ResourceType.KNOWLEDGE, "x").name.rsplit("/", 2)[0]
    assert agent_scope == "aidlc/dev/connections" and not name.startswith(agent_scope + "/")
    assert "ingestion" not in TERRAFORM["agents.tf"].split('data "aws_iam_policy_document"')[1]


def test_the_ingestion_function_is_invoked_only_by_the_intake_bucket_and_can_only_read_it():
    ingestion = TERRAFORM["ingestion.tf"]
    permission = ingestion.split('resource "aws_lambda_permission" "ingestion_from_intake"')[1]
    permission = permission.split("\n}\n")[0]
    assert 'principal      = "s3.amazonaws.com"' in permission
    assert 'source_arn     = aws_s3_bucket.this["intake"].arn' in permission
    assert "source_account = var.account_id" in permission
    assert ingestion.count("lambda:InvokeFunction") == 1
    assert (
        'events              = ["s3:ObjectCreated:*"]' in ingestion
        and "ObjectRemoved" not in ingestion
    )
    assert "filter_prefix       = lambda_function.value" in ingestion
    policy = ingestion.split('data "aws_iam_policy_document" "ingestion"')[1]
    policy = policy.split('resource "aws_iam_role_policy" "ingestion"')[0]
    actions = set(re.findall(r'"([a-z0-9-]+:[A-Z][A-Za-z*]+)"', policy)) - {"kms:ViaService"}
    assert actions == {
        "logs:CreateLogStream", "logs:PutLogEvents", "s3:GetObject", "s3:GetObjectVersion",
        "kms:Decrypt", "bedrock:InvokeModel", "secretsmanager:GetSecretValue", "sqs:SendMessage",
        "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets",
        "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses",
        "ec2:UnassignPrivateIpAddresses",
    }  # fmt: skip
    assert '"${aws_s3_bucket.this["intake"].arn}/${prefix}*"' in ingestion
    # Private subnets, its own security group, no route to the internet, bounded and observable.
    assert "security_group_ids = [aws_security_group.ingestion[0].id]" in ingestion
    assert "0.0.0.0/0" not in ingestion
    assert "maximum_retry_attempts       = 2" in ingestion and "on_failure" in ingestion
    assert "reserved_concurrent_executions = var.ingestion_reserved_concurrency" in ingestion
    # The intake bucket gets every control the other data buckets get, and no workload but
    # the ingestion function is granted it.
    assert "intake = " in TERRAFORM["storage.tf"]
    for name in ("agents.tf", "control_plane.tf"):
        assert "intake" not in TERRAFORM[name], name


def test_the_ingestion_schema_is_additive_and_only_the_writer_can_write():
    reader = (ROOT / "infrastructure/database/knowledge.sql").read_text()
    sql = (ROOT / "infrastructure/database/knowledge-ingestion.sql").read_text()
    statements = [
        "\n".join(line for line in part.splitlines() if not line.startswith("--")).strip()
        for part in sql.split("\n--;\n")
    ]
    assert all(statements)
    for statement in statements:  # nothing alters, drops or rebuilds what already exists
        assert not re.search(r"\b(DROP|ALTER|TRUNCATE|REINDEX|RENAME)\b", statement), statement
    assert "CREATE TABLE IF NOT EXISTS knowledge.ingested_objects" in sql
    assert "PRIMARY KEY (bucket, object_key, embedding_profile)" in sql
    assert "GRANT SELECT, INSERT, DELETE ON knowledge.chunks TO aidlc_ingest_writer" in sql
    assert (
        "GRANT SELECT, INSERT, UPDATE ON knowledge.ingested_objects TO aidlc_ingest_writer" in sql
    )
    assert "aidlc_reader" not in sql and "aidlc_ingest_writer" not in reader
    assert "PASSWORD" not in sql
    script = (ROOT / "scripts/deploy/platform.sh").read_text()
    assert "for schema in knowledge.sql knowledge-ingestion.sql; do" in script
    assert "set_credential aidlc_ingest_writer" in script
    example = (STACK / "ingestion.dev.tfvars.example").read_text()
    assert not re.search(r"\b\d{12}\b", example) and "ingestion_routes = [" in example
