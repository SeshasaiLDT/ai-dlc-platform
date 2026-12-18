# The five capability agents on Bedrock AgentCore Runtime.
#
# One image, five runtimes: AIDLC_CAPABILITY_CAPABILITY selects the agent. Each runtime has its
# own execution role, so a capability can read only the connection secrets its binding types
# need. Inbound requests must carry a token from the configured identity provider (AgentCore
# rejects the rest) and the Authorization header is passed through so the agent validates the
# same token again and authorizes the caller itself.

resource "aws_ecr_repository" "this" {
  for_each             = toset(["control-plane", "agent", "ingestion"])
  name                 = "${local.name}/${each.key}"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.data.arn
  }
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the most recent 30 builds for rollback"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 30 }
      action       = { type = "expire" }
    }]
  })
}

locals {
  agent_image = local.agents_enabled ? "${aws_ecr_repository.this["agent"].repository_url}@${var.agent_image_digest}" : null

  # AgentCore runtime names allow letters, digits and underscores only.
  runtime_names = { for capability in local.capabilities : capability => replace("${local.name}_${capability}", "-", "_") }

  agent_table_actions = [
    "dynamodb:GetItem",
    "dynamodb:Query",
    "dynamodb:PutItem",
    "dynamodb:DeleteItem",
    "dynamodb:TransactWriteItems",
    "dynamodb:ConditionCheckItem",
  ]
}

data "aws_iam_policy_document" "agent_trust" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${local.partition}:bedrock-agentcore:${var.region}:${var.account_id}:*"]
    }
  }
}

resource "aws_iam_role" "agent" {
  for_each           = toset(local.capabilities)
  name               = "${local.name}-agent-${replace(each.key, "_", "-")}"
  assume_role_policy = data.aws_iam_policy_document.agent_trust.json
}

data "aws_iam_policy_document" "agent" {
  for_each = toset(local.capabilities)

  statement {
    sid       = "PullImage"
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = [aws_ecr_repository.this["agent"].arn]
  }

  statement {
    sid       = "RegistryToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "Logs"
    actions = [
      "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
      "logs:DescribeLogGroups", "logs:DescribeLogStreams",
    ]
    resources = ["arn:${local.partition}:logs:${var.region}:${var.account_id}:log-group:/aws/bedrock-agentcore/runtimes/*"]
  }

  statement {
    sid = "Tracing"
    actions = [
      "xray:PutTraceSegments", "xray:PutTelemetryRecords",
      "xray:GetSamplingRules", "xray:GetSamplingTargets",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "Metrics"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["bedrock-agentcore"]
    }
  }

  statement {
    sid       = "OperationalState"
    actions   = local.agent_table_actions
    resources = [local.table_arn, "${local.table_arn}/index/*"]
  }

  statement {
    sid     = "PayloadsAndArtifacts"
    actions = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = [
      for key, bucket in aws_s3_bucket.this : "${bucket.arn}/*"
      if key == "payload" || startswith(key, "artifact-")
    ]
  }

  statement {
    sid       = "Seed"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.this["config"].arn}/seed/${var.environment}.json"]
  }

  statement {
    sid       = "DataKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.data.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.region}.amazonaws.com", "secretsmanager.${var.region}.amazonaws.com"]
    }
  }

  dynamic "statement" {
    for_each = length(var.model_resource_arns) > 0 ? [1] : []

    content {
      sid       = "RegisteredModels"
      actions   = ["bedrock:InvokeModel"]
      resources = var.model_resource_arns
    }
  }

  statement {
    sid       = "EmbeddingModel"
    actions   = ["bedrock:InvokeModel"]
    resources = ["arn:${local.partition}:bedrock:${var.region}::foundation-model/${var.embedding_model_id}"]
  }

  # Reranking for hybrid retrieval, for the capabilities that can read knowledge at all.
  # bedrock:Rerank has no resource type to scope to; the model it may use is named by the
  # InvokeModel statement that the same call requires.
  dynamic "statement" {
    for_each = local.rerank_enabled && contains(lookup(var.agent_secret_types, each.key, []), "knowledge") ? [1] : []

    content {
      sid       = "Rerank"
      actions   = ["bedrock:Rerank"]
      resources = ["*"]
    }
  }

  dynamic "statement" {
    for_each = local.rerank_enabled && contains(lookup(var.agent_secret_types, each.key, []), "knowledge") ? [1] : []

    content {
      sid       = "RerankModel"
      actions   = ["bedrock:InvokeModel"]
      resources = [var.rerank_model_arn]
    }
  }

  # Only this environment's connection secrets, and only the binding types this capability
  # uses. A binding of any other type resolves to an access-denied error at the secret store.
  dynamic "statement" {
    for_each = length(lookup(var.agent_secret_types, each.key, [])) > 0 ? [1] : []

    content {
      sid     = "ConnectionSecrets"
      actions = ["secretsmanager:GetSecretValue"]
      resources = [
        for type in var.agent_secret_types[each.key] :
        "arn:${local.partition}:secretsmanager:${var.region}:${var.account_id}:secret:${local.secret_path}/${type}/*"
      ]
    }
  }
}

resource "aws_iam_role_policy" "agent" {
  for_each = toset(local.capabilities)
  name     = "agent"
  role     = aws_iam_role.agent[each.key].id
  policy   = data.aws_iam_policy_document.agent[each.key].json
}

resource "aws_bedrockagentcore_agent_runtime" "agent" {
  for_each           = local.agents_enabled ? toset(local.capabilities) : toset([])
  agent_runtime_name = local.runtime_names[each.key]
  description        = "AI-DLC ${each.key} agent (${var.environment}), build ${var.build_id}"
  role_arn           = aws_iam_role.agent[each.key].arn

  agent_runtime_artifact {
    container_configuration {
      container_uri = local.agent_image
    }
  }

  network_configuration {
    network_mode = "VPC"

    network_mode_config {
      subnets         = [for subnet in aws_subnet.private : subnet.id]
      security_groups = [aws_security_group.agents.id]
    }
  }

  protocol_configuration {
    server_protocol = "A2A"
  }

  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url   = local.oidc_discovery_url
      allowed_clients = [local.oidc_client_id]
    }
  }

  request_header_configuration {
    request_header_allowlist = ["Authorization"]
  }

  environment_variables = {
    AIDLC_CAPABILITY_CAPABILITY           = each.key
    AIDLC_CAPABILITY_DEPENDENCIES         = "ai_dlc.deployment.agents:dependencies"
    AIDLC_CAPABILITY_RESOURCE_ENVIRONMENT = var.environment
    AIDLC_CAPABILITY_AGENT_VERSION        = "1.0.0"
    AIDLC_CAPABILITY_BIND_HOST            = "0.0.0.0"
    AIDLC_CAPABILITY_BIND_PORT            = "9000"
    AIDLC_CAPABILITY_ENDPOINT_PATH        = "/"

    AIDLC_DEPLOY_ENVIRONMENT         = var.environment
    AIDLC_DEPLOY_BUILD_ID            = var.build_id
    AIDLC_DEPLOY_REGION              = var.region
    AIDLC_DEPLOY_TABLE_NAME          = local.table_name
    AIDLC_DEPLOY_PAYLOAD_BUCKET      = aws_s3_bucket.this["payload"].id
    AIDLC_DEPLOY_ARTIFACT_BUCKETS    = jsonencode(local.artifact_buckets)
    AIDLC_DEPLOY_OIDC_ISSUER         = local.oidc_issuer
    AIDLC_DEPLOY_OIDC_JWKS_URI       = local.oidc_jwks_uri
    AIDLC_DEPLOY_OIDC_AUDIENCES      = local.oidc_client_id
    AIDLC_DEPLOY_IDENTITY_PROVIDER   = local.identity_provider
    AIDLC_DEPLOY_SEED_URI            = local.seed_uri
    AIDLC_DEPLOY_SECRET_PREFIX       = var.secret_prefix
    AIDLC_DEPLOY_CONFIGURATION_STORE = var.configuration_store
    AIDLC_DEPLOY_CONNECTION_HOSTS    = join(",", var.connection_hosts)
    # Enterprise tools leave the runtime only as signed MCP calls to this Gateway. The
    # permission to call it and to write invocation records comes from the Gateway stack.
    AIDLC_DEPLOY_GATEWAY_URL          = local.gateway_url
    AIDLC_DEPLOY_GATEWAY_ID           = local.gateway_id
    AIDLC_DEPLOY_GATEWAY_TARGETS      = jsonencode(local.gateway_target_ids)
    AIDLC_DEPLOY_INVOCATION_TABLE     = local.invocation_table
    AIDLC_DEPLOY_EMBEDDING_MODEL_ID   = var.embedding_model_id
    AIDLC_DEPLOY_EMBEDDING_DIMENSIONS = tostring(var.embedding_dimensions)
    AIDLC_DEPLOY_EMBEDDING_PROFILE    = var.embedding_profile
    AIDLC_DEPLOY_RETRIEVAL_MODE       = var.retrieval_mode
    AIDLC_DEPLOY_RERANK_MODEL_ARN     = var.rerank_model_arn
    AIDLC_DEPLOY_RETRIEVAL_SETTINGS   = jsonencode(var.retrieval_settings)
  }

  depends_on = [
    aws_iam_role_policy.agent,
    aws_vpc_endpoint.interface,
    aws_vpc_endpoint.gateway,
    aws_cloudformation_stack.operational_state,
  ]
}

locals {
  artifact_buckets = { for alias in var.artifact_bucket_aliases : alias => aws_s3_bucket.this["artifact-${alias}"].id }

  agent_endpoints = {
    for capability, runtime in aws_bedrockagentcore_agent_runtime.agent :
    capability => "https://bedrock-agentcore.${var.region}.amazonaws.com/runtimes/${urlencode(runtime.agent_runtime_arn)}/invocations/"
  }
  agent_runtime_ids = {
    for capability, runtime in aws_bedrockagentcore_agent_runtime.agent : capability => runtime.agent_runtime_id
  }
}

# -- hybrid retrieval ----------------------------------------------------------------------------

locals {
  rerank_enabled = var.rerank_model_arn != ""
}

check "reranking_needs_hybrid_retrieval" {
  assert {
    condition     = var.rerank_model_arn == "" || var.retrieval_mode == "hybrid"
    error_message = "rerank_model_arn is set but retrieval_mode is not \"hybrid\": the agents would refuse to start."
  }
}
