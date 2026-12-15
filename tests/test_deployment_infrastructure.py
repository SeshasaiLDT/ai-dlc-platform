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
        if name != "agents.tf":
            assert "secretsmanager:Get" not in text, name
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
