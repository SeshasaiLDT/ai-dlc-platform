"""The infrastructure definitions agree with the code they deploy (AIDLC-87, AIDLC-88).

Static checks only: no Terraform binary, no Docker, no AWS. ``terraform validate`` and the
image builds run in CI (see .github/workflows/ci.yml); these catch the drift those cannot see,
such as an environment variable the code would reject at start-up.
"""

import importlib
import json
import re
from datetime import UTC, datetime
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
        if name not in ("agents.tf", "ingestion.tf", "connections.tf"):
            assert "secretsmanager:Get" not in text, name
    # The control plane never reads a connection secret, in any configuration mode. To test a
    # connection it may only invoke the validation functions, by name.
    control = TERRAFORM["control_plane.tf"]
    assert "secretsmanager" not in control and "local.secret_path" not in control
    grant = control[control.index('sid     = "ConnectionValidation"') :]
    assert 'actions = ["lambda:InvokeFunction"]' in grant[:120]
    assert "for name in values(local.validator_names)" in grant[:260]
    assert re.search(r'variable "configuration_store" \{.*?default\s+= "seed"', ALL, re.S)
    # The functions that do read them: one grant, scoped to each function's own secret types
    # under this environment's connection path.
    functions = TERRAFORM["connections.tf"]
    assert functions.count("secretsmanager:Get") == 1
    assert (
        "for type in local.connection_secret_types[each.key] :\n"
        '      "arn:${local.partition}:secretsmanager:${var.region}:${var.account_id}'
        ':secret:${local.secret_path}/${type}/*"'
    ) in functions
    assert 'providers = ["git-repository", "jira", "servicenow"]' in functions
    assert 'knowledge = ["knowledge"]' in functions
    for target, kind in (
        ("Jira", "jira"),
        ("ServiceNow", "servicenow"),
        ("RemoteGit", "git-repository"),
    ):
        assert re.search(
            rf'{target}\s+= \{{ slug = "[a-z]+", secret_type = "{kind}" \}}', functions
        )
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
                # No resource type exists to scope it to; the model is named by InvokeModel.
                "bedrock:Rerank",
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
    # Applied after the base schema and before the lexical schema, whose triggers then serve
    # the rows this role writes.
    assert "for schema in knowledge.sql knowledge-ingestion.sql knowledge-lexical.sql; do" in script
    assert "set_credential aidlc_ingest_writer" in script
    example = (STACK / "ingestion.dev.tfvars.example").read_text()
    assert not re.search(r"\b\d{12}\b", example) and "ingestion_routes = [" in example


# -- hybrid retrieval ----------------------------------------------------------------------------

LEXICAL_SQL = (ROOT / "infrastructure/database/knowledge-lexical.sql").read_text()


def test_hybrid_retrieval_is_off_unless_configured_and_reranking_adds_only_what_it_needs():
    variables, agents, network = (TERRAFORM[n] for n in ("variables.tf", "agents.tf", "network.tf"))
    mode = variables.split('variable "retrieval_mode"')[1].split("\nvariable ")[0]
    arn = variables.split('variable "rerank_model_arn"')[1].split("\nvariable ")[0]
    assert 'default     = "semantic"' in mode and 'default     = ""' in arn
    assert "foundation-model|inference-profile" in arn
    for name in ("RETRIEVAL_MODE", "RERANK_MODEL_ARN", "RETRIEVAL_SETTINGS"):
        assert f"AIDLC_DEPLOY_{name} " in agents
    assert 'rerank_enabled = var.rerank_model_arn != ""' in agents
    assert 'check "reranking_needs_hybrid_retrieval"' in agents
    # Two statements, both only when a model is configured and only for knowledge readers.
    rerank = agents.split('sid       = "Rerank"')[1].split("\n  }")[0]
    model = agents.split('sid       = "RerankModel"')[1].split("\n  }")[0]
    assert 'actions   = ["bedrock:Rerank"]' in rerank
    assert 'actions   = ["bedrock:InvokeModel"]' in model
    assert "resources = [var.rerank_model_arn]" in model and '"*"' not in model
    condition = (
        "local.rerank_enabled && contains(lookup(var.agent_secret_types, each.key, []), "
        '"knowledge") ? [1] : []'
    )
    assert agents.count(condition) == 2
    assert ALL.count('"bedrock:Rerank"') == 1 and "aws-marketplace" not in ALL
    # The Rerank API lives on bedrock-agent-runtime; agents have no internet route to it.
    assert 'var.rerank_model_arn != "" ? ["bedrock-agent-runtime"] : []' in network
    assert "private_dns_enabled = true" in network


def test_the_lexical_migration_is_additive_and_grants_the_reader_only_what_it_reads():
    statements = [part.strip() for part in LEXICAL_SQL.split("\n--;\n")]
    code = "\n".join(
        line for line in LEXICAL_SQL.splitlines() if not line.lstrip().startswith("--")
    )
    for forbidden in (
        "DROP TABLE", "DROP COLUMN", "ALTER COLUMN", "TRUNCATE knowledge", "CREATE EXTENSION",
        "ts_rank", "to_tsvector", "CREATE ROLE", "PASSWORD", "GRANT ALL",
        "DROP INDEX", "REINDEX", "VACUUM FULL",
    ):  # fmt: skip
        assert forbidden not in code, forbidden
    # New columns are nullable and have no default: a catalog change, not a table rewrite.
    columns = [s for s in statements if "ADD COLUMN" in s]
    assert len(columns) == 2
    for column in columns:
        assert "IF NOT EXISTS" in column and "DEFAULT" not in column and "NOT NULL" not in column
    assert "embedding" not in code.replace("embedding_profile", "")
    grants = re.findall(r"GRANT (.+?) TO (\w+)", code, re.S)
    assert len(grants) == 1 and grants[0][1] == "aidlc_reader"
    assert grants[0][0].split(" ON ")[0] == "SELECT"
    assert "chunks_lexical_corpus" in grants[0][0] and "chunks_lexical_terms" in grants[0][0]
    # Statistics are keyed by initiative and source, and written only by definer-rights triggers.
    for table in ("chunks_lexical_corpus", "chunks_lexical_terms"):
        definition = code.split(f"CREATE TABLE IF NOT EXISTS knowledge.{table}")[1].split(")\n")[0]
        assert "initiative_id" in definition and "knowledge_source_id" in definition
    assert code.count("SECURITY DEFINER") == 2
    assert code.count("SET search_path = pg_catalog, pg_temp") == 2
    for function in ("lexical_backfill(integer)", "lexical_refresh_statistics()"):
        assert f"REVOKE ALL ON FUNCTION knowledge.{function} FROM PUBLIC" in code
    for statement in statements:
        if statement.lstrip("- \n").startswith(("CREATE", "ALTER")) and "FUNCTION" not in statement:
            assert re.search(r"IF NOT EXISTS|OR REPLACE", statement), statement[:60]


def test_the_database_command_applies_the_lexical_schema_after_the_base_schema_and_backfills():
    script = (ROOT / "scripts/deploy/platform.sh").read_text()
    database = script.split("cmd_database() {")[1].split("\ncmd_smoke()")[0]
    # After the base schema, and after any other schema file a later change adds to the list.
    assert re.search(
        r"for schema in knowledge\.sql( [\w.-]+)* knowledge-lexical\.sql; do", database
    )
    # The backfill must finish before any credential is set: a failure exits first.
    applied, backfill = database.index("Schema applied."), database.index("lexical_backfill number")
    assert applied < backfill < database.index("ALTER ROLE ")
    loop = script.split("\nlexical_backfill() {")[1].split("\n}\n")[0]
    assert "lexical_backfill(500)" in loop
    # A batch that changes nothing ends the loop only when no row is pending.
    zero = loop.index('if [ "$changed" -gt 0 ]')
    pending = loop.index("WHERE lexical_tf IS NULL")
    assert zero < pending < loop.index('if [ "$pending" -eq 0 ]') < loop.index("return 0")
    assert loop.count("return 0") == 1 and "break" not in loop
    assert loop.count("die ") == 4 and 'sleep "$delay"' in loop and "-le 60" in loop


def test_validation_runs_in_its_own_functions_with_only_what_each_needs():
    functions = TERRAFORM["connections.tf"]
    validator = functions[functions.index('resource "aws_lambda_function" "validator"') :]
    validator = validator[: validator.index("\n}\n")]
    assert 'command = ["ai_dlc.deployment.connection_validator.handler"]' in validator
    assert "image_uri     = local.control_plane_uri" in validator
    # Only the knowledge validator is in the VPC, on the private subnets, behind a security
    # group whose only non-AWS destination is the database.
    assert 'for_each = each.key == "knowledge" ? [1] : []' in validator
    assert (
        "aws_subnet.private" in validator
        and "aws_security_group.knowledge_validator.id" in validator
    )
    egress = re.findall(
        r'resource "aws_vpc_security_group_egress_rule" "knowledge_validator_(\w+)" \{(.*?)\n\}',
        functions,
        re.S,
    )
    assert sorted(name for name, _ in egress) == ["database", "dynamodb", "endpoints"]
    assert all("cidr_ipv4" not in body for _, body in egress)
    assert (
        'resource "aws_vpc_security_group_ingress_rule" "database_from_knowledge_validator"'
        in functions
    )
    # A validator reads connection records only, and writes nothing.
    records = functions[functions.index('sid       = "ConnectionRecords"') :][:400]
    assert 'actions   = ["dynamodb:GetItem"]' in records
    assert '"dynamodb:LeadingKeys"' in records and '["PLATFORM#CONNECTIONS"]' in records
    # Its settings are the ones the validator reads.
    names = set(re.findall(r"AIDLC_DEPLOY_([A-Z_]+)\s*=", validator))
    assert names == {
        "VALIDATOR_SCOPE", "ENVIRONMENT", "REGION", "TABLE_NAME", "SECRET_PREFIX",
        "CONNECTION_HOSTS",
    }  # fmt: skip


def test_the_gateway_its_targets_and_the_agents_are_wired_together():
    functions, agents = TERRAFORM["connections.tf"], TERRAFORM["agents.tf"]
    target = functions[functions.index('resource "aws_lambda_function" "gateway_target"') :]
    target = target[: target.index("\n}\n")]
    assert 'command = ["ai_dlc.deployment.gateway_target.handler"]' in target
    assert "vpc_config" not in target
    assert "AIDLC_DEPLOY_GATEWAY_TARGET      = each.key" in target
    assert "AIDLC_DEPLOY_GATEWAY_PARAMETER   = local.gateway_parameter" in target
    # Off by default, and only with durable configuration.
    assert re.search(r'variable "enterprise_tools_enabled" \{.*?default\s+= false', ALL, re.S)
    assert (
        "tools_enabled       = var.enterprise_tools_enabled && local.connections_enabled"
        in functions
    )
    # One stack: every agent role may call the Gateway; each target consumes invocations.
    stack = functions[functions.index('resource "aws_cloudformation_stack" "enterprise_gateway"') :]
    assert 'RuntimeRoleNames             = join(",", [for capability in local.capabilities' in stack
    template = json.loads((ROOT / "infrastructure/agentcore/gateway.json").read_text())
    assert template["Parameters"]["RuntimeRoleNames"]["Type"] == "CommaDelimitedList"
    for policy in ("RuntimeGatewayInvokePolicy", "RuntimeInvocationWritePolicy"):
        assert template["Resources"][policy]["Properties"]["Roles"] == {"Ref": "RuntimeRoleNames"}
    assert set(re.findall(r"^    (\w+)\s+=", stack[: stack.index("\n}\n")], re.M)) == set(
        template["Parameters"]
    )
    # Agents and the control plane learn the Gateway from the stack's outputs.
    for name in ("GATEWAY_URL", "GATEWAY_ID", "GATEWAY_TARGETS", "INVOCATION_TABLE"):
        assert (
            f"AIDLC_DEPLOY_{name}" in agents
            and f"AIDLC_DEPLOY_{name}" in TERRAFORM["control_plane.tf"]
        )
    for output in (
        "GatewayId",
        "JiraTargetId",
        "ServiceNowTargetId",
        "RemoteGitTargetId",
        "InvocationTableName",
    ):
        assert output in template["Outputs"] and f'"{output}"' in functions
    # The parameter the targets read holds exactly the four identifiers, none secret.
    parameter = functions[functions.index('resource "aws_ssm_parameter" "enterprise_gateway"') :]
    assert set(re.findall(r"^    (\w+)\s+=", parameter[: parameter.index("\n}\n")], re.M)) == {
        "gateway_url", "gateway_id", "gateway_targets", "invocation_table",
    }  # fmt: skip
    assert 'type        = "String"' in parameter


# -- TLS to the knowledge database ---------------------------------------------------------------


def test_images_reaching_the_knowledge_database_trust_the_rds_ca_and_the_system_cas():
    """The knowledge validation function runs the control-plane image, so that image carries
    the same extended trust store as the ingestion and agent images."""
    images = ROOT / "infrastructure/images"
    expected = {
        "agent.Dockerfile": "/etc/ssl/certs/ca-certificates.crt",
        "ingestion.Dockerfile": "/etc/pki/tls/certs/ca-bundle.crt",
        "control-plane.Dockerfile": "/etc/pki/tls/certs/ca-bundle.crt",
    }
    for name, system_bundle in expected.items():
        text = (images / name).read_text()
        assert (
            "ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
            in text
        )
        # Appended to the system bundle (never replacing it), in a new file the process is told
        # to use; the bundle is not downloaded from anywhere else.
        directory = system_bundle.rsplit("/", 1)[0]
        assert f"cat {system_bundle} /tmp/rds-ca.pem > {directory}/aidlc-ca-bundle.pem" in text, (
            name
        )
        assert f"SSL_CERT_FILE={directory}/aidlc-ca-bundle.pem" in text, name
        assert text.count("rds.amazonaws.com") == 1, name
    # The knowledge validator is an instance of that image.
    functions = TERRAFORM["connections.tf"]
    validator = functions[functions.index('resource "aws_lambda_function" "validator"') :]
    assert "image_uri     = local.control_plane_uri" in validator[: validator.index("\n}\n")]
    assert "local.control_plane_uri = " not in functions
    assert 'aws_ecr_repository.this["control-plane"]' in TERRAFORM["control_plane.tf"]


def test_the_database_driver_verifies_the_certificate_and_the_host_name(monkeypatch, tmp_path):
    import ssl
    import sys
    import types

    from ai_dlc.adapters.knowledge.pgvector import pg8000_connect
    from ai_dlc.application.secrets.models import ConnectionSecret

    seen = {}

    class DatabaseError(Exception):
        pass

    def connect(**kwargs):
        seen.update(kwargs)
        return types.SimpleNamespace(autocommit=True)

    dbapi = types.SimpleNamespace(connect=connect, DatabaseError=DatabaseError)
    monkeypatch.setitem(sys.modules, "pg8000", types.SimpleNamespace(dbapi=dbapi))
    monkeypatch.setitem(sys.modules, "pg8000.dbapi", dbapi)
    secret = ConnectionSecret(
        {"username": "u", "password": "p", "host": "db.internal.test", "dbname": "k"}, "v1"
    )
    pg8000_connect(secret)
    context = seen["ssl_context"]
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname is True
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2

    # The trust store the image configures is the one the context uses: a CA written to the
    # file named by SSL_CERT_FILE is trusted, and the system CAs are the same context's.
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test RDS Root CA")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    bundle = tmp_path / "aidlc-ca-bundle.pem"
    bundle.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    pg8000_connect(secret)
    trusted = seen["ssl_context"].get_ca_certs()
    assert any(
        dict(item[0] for item in entry["subject"]).get("commonName") == "Test RDS Root CA"
        for entry in trusted
    )


# -- What a Gateway target function may do in the operational table ------------------------------


def _target_statements() -> dict[str, dict]:
    """The ``dynamic "statement"`` blocks of the target functions' role, by sid."""
    import re

    text = TERRAFORM["connections.tf"]
    found = {}
    for block in re.finditer(
        r'dynamic "statement" \{\s*for_each = startswith\(each.key, "target-"\)', text
    ):
        body = text[block.start() : text.index("\n  }\n", block.start())]
        sid = re.search(r'sid\s*=\s*"(\w+)"', body)
        if sid is None:
            continue
        actions = re.search(r"actions\s*=\s*\[(.*?)\]", body, re.S)
        values = re.search(r'variable\s*=\s*"dynamodb:LeadingKeys"\s*values\s*=\s*(\S+)', body)
        found[sid.group(1)] = {
            "effect": (re.search(r'effect\s*=\s*"(\w+)"', body) or [None, "Allow"])[1],
            "actions": re.findall(r'"(dynamodb:\w+)"', actions.group(1)) if actions else [],
            "keys": values.group(1) if values else None,
            "test": (
                re.search(r'test\s*=\s*"(\w+:?\w*)"\s*variable\s*=\s*"dynamodb:LeadingKeys"', body)
                or [None, None]
            )[1],
            "resources": re.search(r"resources\s*=\s*\[(.*?)\]", body, re.S).group(1),
        }
    return found


def _partitions(name: str) -> list[str]:
    import re

    block = re.search(
        rf"target_{name}_partitions\s*=\s*\[(.*?)\]", TERRAFORM["connections.tf"], re.S
    )
    return re.findall(r'"([^"]+)"', block.group(1))


def test_target_functions_have_separate_scoped_statements_for_reads_approvals_and_audit():
    statements = _target_statements()
    allowed = {
        k: v
        for k, v in statements.items()
        if v["effect"] == "Allow" and any(a.startswith("dynamodb:") for a in v["actions"])
    }
    assert set(allowed) == {"ConfigurationRead", "ApprovalRead", "AuditWrite"}
    assert allowed["ConfigurationRead"]["actions"] == ["dynamodb:GetItem", "dynamodb:Query"]
    assert allowed["ApprovalRead"]["actions"] == ["dynamodb:GetItem", "dynamodb:Query"]
    assert allowed["AuditWrite"]["actions"] == ["dynamodb:PutItem"]
    for sid, expected in (
        ("ConfigurationRead", "configuration"),
        ("ApprovalRead", "approval"),
        ("AuditWrite", "audit"),
    ):
        statement = allowed[sid]
        assert statement["test"] == "ForAllValues:StringLike", sid
        assert statement["keys"] == f"local.target_{expected}_partitions", sid
        # The table only: no index (no scan-like reads through a GSI), no other resource.
        assert statement["resources"].strip() == "local.table_arn", sid
    # No statement for target functions allows anything else in DynamoDB, and the old
    # table-wide grant (index wildcard included) is gone.
    assert "/index/*" not in "".join(v["resources"] for k, v in allowed.items())
    assert all(v["keys"] for v in allowed.values())


def test_target_functions_are_denied_every_write_outside_the_audit_partitions():
    statements = _target_statements()
    outside = statements["DenyConfigurationWrites"]
    assert outside["effect"] == "Deny" and outside["actions"] == ["dynamodb:PutItem"]
    assert outside["test"] == "ForAnyValue:StringNotLike"
    assert outside["keys"] == "local.target_audit_partitions"
    others = statements["DenyOtherWrites"]
    assert others["effect"] == "Deny"
    assert set(others["actions"]) == {
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:BatchWriteItem",
        "dynamodb:TransactWriteItems",
    }


def test_the_partition_patterns_cover_what_is_needed_and_never_what_must_not_change():
    """Check the patterns against real keys built by the storage layer."""
    from fnmatch import fnmatchcase

    from ai_dlc.adapters.dynamodb import keys

    def matches(patterns, partition):
        return any(fnmatchcase(partition, pattern) for pattern in patterns)

    configuration, approval, audit = (
        _partitions("configuration"),
        _partitions("approval"),
        _partitions("audit"),
    )
    when = datetime(2026, 1, 2, tzinfo=UTC)
    writable = {
        "audit": keys.audit_pk("travel-platform", when),
        "platform audit": keys.audit_pk(None, when),
    }
    for name, partition in writable.items():
        assert matches(audit, partition), name
    must_not_be_writable = {
        "initiative configuration": keys.initiative_config_pk("travel-platform"),
        "memberships": keys.initiative_members_pk("travel-platform"),
        "a principal's memberships": keys.principal_memberships_pk("dana"),
        "initiative directory": keys.INITIATIVE_DIRECTORY_PK,
        "platform administrators": keys.PLATFORM_ADMINS_PK,
        "connection definitions": keys.CONNECTIONS_PK,
        "resource bindings": keys.BINDINGS_PK,
        "model registry": keys.MODEL_REGISTRY_PK,
        "approval decisions": keys.tool_approval_pk("travel-platform", "approval-1"),
        "approval pointer": keys.tool_approval_lookup_pk("approval-1"),
        "approval request key": keys.tool_approval_request_key_pk("a" * 64),
        "pending approvals": keys.tool_approvals_pending_pk("travel-platform"),
        "principal approvals": keys.principal_tool_approvals_pk("dana"),
        "workspaces": keys.workspace_pk("travel-platform", "ws-1"),
        "artifacts": keys.artifact_pk("travel-platform", "art-1"),
        "traces": keys.trace_pk("travel-platform", "trace-1"),
    }
    for name, partition in must_not_be_writable.items():
        assert not matches(audit, partition), f"audit grant reaches {name}"
    # Reads: what the target functions need is there, and nothing of other state.
    needed = {
        "initiative configuration": (configuration, keys.initiative_config_pk("travel-platform")),
        "memberships": (configuration, keys.initiative_members_pk("travel-platform")),
        "initiative directory": (configuration, keys.INITIATIVE_DIRECTORY_PK),
        "platform administrators": (configuration, keys.PLATFORM_ADMINS_PK),
        "connection definitions": (configuration, keys.CONNECTIONS_PK),
        "resource bindings": (configuration, keys.BINDINGS_PK),
        "approval record": (approval, keys.tool_approval_pk("travel-platform", "approval-1")),
        "approval pointer": (approval, keys.tool_approval_lookup_pk("approval-1")),
        "approval request key": (approval, keys.tool_approval_request_key_pk("a" * 64)),
    }
    for name, (patterns, partition) in needed.items():
        assert matches(patterns, partition), f"target functions cannot read {name}"
    readable = configuration + approval
    for name in (
        "workspaces",
        "artifacts",
        "traces",
        "model registry",
        "principal approvals",
        "pending approvals",
        "principal approvals",
    ):
        assert not matches(readable, must_not_be_writable[name]), f"reads reach {name}"
    assert not matches(readable, keys.audit_pk("travel-platform", when))


def test_validation_functions_still_read_only_connection_records():
    text = TERRAFORM["connections.tf"]
    block = text[text.index('sid       = "ConnectionRecords"') :]
    block = block[: block.index("\n  }\n")]
    assert 'actions   = ["dynamodb:GetItem"]' in block
    assert 'values   = ["PLATFORM#CONNECTIONS"]' in block
