# The platform API: API Gateway HTTP API -> Lambda (container image) -> control plane.
#
# The function validates every bearer token itself; the gateway's JWT authorizer is an extra
# gate in front of it, not the authorization. With seed configuration it has no access to
# connection secrets. With configuration_store = "dynamodb" it administers connections, so it
# reads connection secrets (to validate them against the provider, never to return them) and
# lists Bedrock models; it still has no network path to the knowledge database. Long-running
# work (task.resume) is handed to an asynchronous invocation of the same function, so the
# browser's request returns at once and polls task.status.

locals {
  function_name     = "${local.name}-control-plane"
  function_arn      = "arn:${local.partition}:lambda:${var.region}:${var.account_id}:function:${local.function_name}"
  durable_config    = var.configuration_store == "dynamodb"
  control_plane_uri = local.control_plane_enabled ? "${aws_ecr_repository.this["control-plane"].repository_url}@${var.control_plane_image_digest}" : null
}

resource "aws_cloudwatch_log_group" "control_plane" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "control_plane" {
  name = local.function_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

data "aws_iam_policy_document" "control_plane" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.control_plane.arn}:*"]
  }

  statement {
    sid = "OperationalState"
    actions = [
      "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:DeleteItem",
      "dynamodb:TransactWriteItems", "dynamodb:ConditionCheckItem",
    ]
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
      values   = ["s3.${var.region}.amazonaws.com"]
    }
  }

  statement {
    sid       = "DetachedDrive"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.function_arn]
  }

  # Connection administration: ask the validation functions. The control plane reads no
  # connection secret itself; those functions (connections.tf) hold that permission.
  dynamic "statement" {
    for_each = local.durable_config ? [1] : []

    content {
      sid     = "ConnectionValidation"
      actions = ["lambda:InvokeFunction"]
      resources = [
        for name in values(local.validator_names) :
        "arn:${local.partition}:lambda:${var.region}:${var.account_id}:function:${name}"
      ]
    }
  }

  # Model configuration: what Bedrock offers in this region. Listing only; no invocation.
  dynamic "statement" {
    for_each = local.durable_config ? [1] : []

    content {
      sid       = "ModelInventory"
      actions   = ["bedrock:ListFoundationModels", "bedrock:ListInferenceProfiles"]
      resources = ["*"]
    }
  }
}

resource "aws_iam_role_policy" "control_plane" {
  count = local.control_plane_enabled ? 1 : 0
  name  = "control-plane"
  role  = aws_iam_role.control_plane.id
  # The runtime ARN is known during an in-place image update. Referencing the runtime
  # inside the policy data source would nevertheless defer that entire data source to apply,
  # proposing an IAM rewrite on every ordinary image release. Compose this one statement
  # directly so Terraform can compare the exact same ARN-scoped permissions at plan time.
  policy = jsonencode(merge(jsondecode(data.aws_iam_policy_document.control_plane.json), {
    Statement = concat(jsondecode(data.aws_iam_policy_document.control_plane.json).Statement, [{
      Sid      = "AgentHealth"
      Effect   = "Allow"
      Action   = "bedrock-agentcore:GetAgentRuntime"
      Resource = sort([for runtime in aws_bedrockagentcore_agent_runtime.agent : runtime.agent_runtime_arn])
    }])
  }))
}

resource "aws_lambda_function" "control_plane" {
  count         = local.control_plane_enabled ? 1 : 0
  function_name = local.function_name
  role          = aws_iam_role.control_plane.arn
  package_type  = "Image"
  image_uri     = local.control_plane_uri
  architectures = ["arm64"]
  memory_size   = 1024
  timeout       = 900
  description   = "AI-DLC control plane (${var.environment}), build ${var.build_id}"

  environment {
    variables = {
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
      AIDLC_DEPLOY_AGENT_ENDPOINTS     = jsonencode(local.agent_endpoints)
      AIDLC_DEPLOY_AGENT_RUNTIMES      = jsonencode(local.agent_runtime_ids)
      AIDLC_DEPLOY_FUNCTION_NAME       = local.function_name
      AIDLC_DEPLOY_CONFIGURATION_STORE = var.configuration_store
      AIDLC_DEPLOY_PLATFORM_ADMINS     = join(",", var.platform_admins)
      AIDLC_DEPLOY_CONNECTION_HOSTS    = join(",", var.connection_hosts)
      # What the Admin portal's deployment status reports as wired.
      AIDLC_DEPLOY_CONNECTION_VALIDATOR = local.connections_enabled ? local.validator_names["providers"] : ""
      AIDLC_DEPLOY_KNOWLEDGE_VALIDATOR  = local.connections_enabled ? local.validator_names["knowledge"] : ""
      AIDLC_DEPLOY_GATEWAY_URL          = local.gateway_url
      AIDLC_DEPLOY_GATEWAY_ID           = local.gateway_id
      AIDLC_DEPLOY_GATEWAY_TARGETS      = jsonencode(local.gateway_target_ids)
      AIDLC_DEPLOY_INVOCATION_TABLE     = local.invocation_table
    }
  }

  depends_on = [aws_iam_role_policy.control_plane, aws_cloudwatch_log_group.control_plane]
}

# A detached drive is never retried by Lambda: a second run of the same resume is decided by
# the platform's own execution state, not by the invocation service.
resource "aws_lambda_function_event_invoke_config" "control_plane" {
  count                        = local.control_plane_enabled ? 1 : 0
  function_name                = aws_lambda_function.control_plane[0].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}

# -- HTTP API ----------------------------------------------------------------------------------

resource "aws_apigatewayv2_api" "platform" {
  name          = "${local.name}-platform"
  protocol_type = "HTTP"
  description   = "AI-DLC platform API (${var.environment})"
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aidlc/${var.environment}/api-access"
  retention_in_days = var.log_retention_days
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.platform.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit = 100
    throttling_rate_limit  = 50
  }

  # No request bodies, headers or tokens: who called is recorded by the platform's audit trail.
  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.api.arn
    format = jsonencode({
      requestId = "$context.requestId"
      time      = "$context.requestTime"
      routeKey  = "$context.routeKey"
      status    = "$context.status"
      latencyMs = "$context.responseLatency"
      error     = "$context.error.responseType"
    })
  }
}

resource "aws_apigatewayv2_authorizer" "jwt" {
  api_id           = aws_apigatewayv2_api.platform.id
  name             = "oidc"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    issuer   = local.oidc_issuer
    audience = [local.oidc_client_id]
  }
}

resource "aws_apigatewayv2_integration" "control_plane" {
  count                  = local.control_plane_enabled ? 1 : 0
  api_id                 = aws_apigatewayv2_api.platform.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.control_plane[0].invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 29000
}

resource "aws_apigatewayv2_route" "invocations" {
  count              = local.control_plane_enabled ? 1 : 0
  api_id             = aws_apigatewayv2_api.platform.id
  route_key          = "POST /invocations"
  target             = "integrations/${aws_apigatewayv2_integration.control_plane[0].id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}

resource "aws_apigatewayv2_route" "ping" {
  count     = local.control_plane_enabled ? 1 : 0
  api_id    = aws_apigatewayv2_api.platform.id
  route_key = "GET /ping"
  target    = "integrations/${aws_apigatewayv2_integration.control_plane[0].id}"
}

resource "aws_lambda_permission" "api" {
  count         = local.control_plane_enabled ? 1 : 0
  statement_id  = "AllowHttpApi"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.control_plane[0].function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.platform.execution_arn}/*/*"
}
