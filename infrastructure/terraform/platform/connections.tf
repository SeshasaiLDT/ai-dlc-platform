# Connections: the workloads that hold provider credentials, and nothing else that does.
#
#   control plane --invoke--> validation functions      (test a connection, list its targets)
#   agent runtime --MCP-----> AgentCore Gateway --invoke--> target functions (Jira, ServiceNow, Git)
#
# The control plane and the Gateway hold no connection secret. Each function below reads only
# the secret types it serves, under this environment's connection path:
#
#   validate-providers   git-repository, jira, servicenow   internet egress, no database route
#   validate-knowledge   knowledge                           private subnets, database only
#   target-jira          jira                                internet egress
#   target-servicenow    servicenow                          internet egress
#   target-git           git-repository                      internet egress
#
# All five run the control-plane image with a different handler. They exist only with durable
# configuration (configuration_store = "dynamodb"): connections are stored nowhere else.

locals {
  connections_enabled = local.durable_config && local.control_plane_enabled
  tools_enabled       = var.enterprise_tools_enabled && local.connections_enabled

  validators = {
    providers = ["git-repository", "jira", "servicenow"]
    knowledge = ["knowledge"]
  }
  validator_names = { for scope, _ in local.validators : scope => "${local.name}-validate-${scope}" }

  # Gateway target name -> function suffix and the one secret type it reads.
  gateway_targets = {
    Jira       = { slug = "jira", secret_type = "jira" }
    ServiceNow = { slug = "servicenow", secret_type = "servicenow" }
    RemoteGit  = { slug = "git", secret_type = "git-repository" }
  }
  target_names = { for target, item in local.gateway_targets : target => "${local.name}-target-${item.slug}" }

  connection_functions = merge(
    { for scope, name in local.validator_names : "validate-${scope}" => name },
    { for target, name in local.target_names : "target-${local.gateway_targets[target].slug}" => name },
  )
  connection_secret_types = merge(
    { for scope, types in local.validators : "validate-${scope}" => types },
    { for target, item in local.gateway_targets : "target-${item.slug}" => [item.secret_type] },
  )

  gateway_outputs = local.tools_enabled ? aws_cloudformation_stack.enterprise_gateway[0].outputs : {}
  gateway_id      = lookup(local.gateway_outputs, "GatewayId", "")
  # The Gateway's MCP endpoint is derived from its identifier.
  gateway_url = local.tools_enabled ? coalesce(var.enterprise_gateway_url, "https://${local.gateway_id}.gateway.bedrock-agentcore.${var.region}.amazonaws.com/mcp") : ""
  gateway_target_ids = local.tools_enabled ? {
    Jira       = local.gateway_outputs["JiraTargetId"]
    ServiceNow = local.gateway_outputs["ServiceNowTargetId"]
    RemoteGit  = local.gateway_outputs["RemoteGitTargetId"]
  } : {}
  invocation_table = lookup(local.gateway_outputs, "InvocationTableName", "")
  # The operational table's partition-key patterns (dynamodb:LeadingKeys, StringLike: "*"
  # matches any characters) a Gateway target function may touch. IDs never contain "#".
  target_configuration_partitions = [
    "INIT#*#CONFIG",
    "INIT#*#MEMBERS",
    "PLATFORM#INITIATIVES",
    "PLATFORM#ADMINS",
    "PLATFORM#BINDINGS",
    "PLATFORM#CONNECTIONS",
  ]
  target_approval_partitions = ["INIT#*#TOOLAPPROVAL#*", "PLATFORM#TOOLAPPROVAL#*", "PLATFORM#TOOLAPPROVALKEY#*"]
  target_audit_partitions    = ["INIT#*#AUDIT#*", "PLATFORM#AUDIT#*"]

  # Where the target functions read the Gateway's identifiers at cold start. They cannot be
  # environment variables: a target's own ID exists only after the function it points at.
  gateway_parameter = "/aidlc/${var.environment}/enterprise-gateway"
}

# -- roles ---------------------------------------------------------------------------------------

resource "aws_iam_role" "connection_function" {
  for_each = local.connection_functions
  name     = each.value
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_cloudwatch_log_group" "connection_function" {
  for_each          = local.connection_functions
  name              = "/aws/lambda/${each.value}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "connection_function" {
  for_each = local.connection_functions

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.connection_function[each.key].arn}:*"]
  }

  # Only this environment's connection secrets, and only the types this function serves.
  statement {
    sid     = "ConnectionSecrets"
    actions = ["secretsmanager:GetSecretValue"]
    resources = [
      for type in local.connection_secret_types[each.key] :
      "arn:${local.partition}:secretsmanager:${var.region}:${var.account_id}:secret:${local.secret_path}/${type}/*"
    ]
  }

  statement {
    sid       = "ConnectionSecretKey"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.data.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values = concat(
        ["secretsmanager.${var.region}.amazonaws.com"],
        startswith(each.key, "target-") ? ["s3.${var.region}.amazonaws.com"] : [],
      )
    }
  }

  # A validation function reads connection records and nothing else in the table, and writes
  # nothing: the control plane records the result.
  dynamic "statement" {
    for_each = startswith(each.key, "validate-") ? [1] : []

    content {
      sid       = "ConnectionRecords"
      actions   = ["dynamodb:GetItem"]
      resources = [local.table_arn]

      condition {
        test     = "ForAllValues:StringEquals"
        variable = "dynamodb:LeadingKeys"
        values   = ["PLATFORM#CONNECTIONS"]
      }
    }
  }

  # A target function reads configuration and approvals and writes audit events. Each is its
  # own statement, scoped by the table's partition-key convention (docs/architecture/
  # operational-state-model.md), so the function cannot change a membership, an initiative's
  # configuration, a connection, a binding or an approval decision, nor read workspaces,
  # artifacts or anything else. The partitions are what the code touches: a test records its
  # real calls and checks every one against these lists.
  dynamic "statement" {
    for_each = startswith(each.key, "target-") ? [1] : []

    content {
      sid       = "ConfigurationRead"
      actions   = ["dynamodb:GetItem", "dynamodb:Query"]
      resources = [local.table_arn]

      condition {
        test     = "ForAllValues:StringLike"
        variable = "dynamodb:LeadingKeys"
        values   = local.target_configuration_partitions
      }
    }
  }

  dynamic "statement" {
    for_each = startswith(each.key, "target-") ? [1] : []

    content {
      sid       = "ApprovalRead"
      actions   = ["dynamodb:GetItem", "dynamodb:Query"]
      resources = [local.table_arn]

      condition {
        test     = "ForAllValues:StringLike"
        variable = "dynamodb:LeadingKeys"
        values   = local.target_approval_partitions
      }
    }
  }

  dynamic "statement" {
    for_each = startswith(each.key, "target-") ? [1] : []

    content {
      sid       = "AuditWrite"
      actions   = ["dynamodb:PutItem"]
      resources = [local.table_arn]

      condition {
        test     = "ForAllValues:StringLike"
        variable = "dynamodb:LeadingKeys"
        values   = local.target_audit_partitions
      }
    }
  }

  # Belt and braces: whatever is added to this role later, a target function can never write
  # outside the audit partitions, and never update, delete or batch-write at all.
  dynamic "statement" {
    for_each = startswith(each.key, "target-") ? [1] : []

    content {
      sid       = "DenyConfigurationWrites"
      effect    = "Deny"
      actions   = ["dynamodb:PutItem"]
      resources = [local.table_arn]

      condition {
        test     = "ForAnyValue:StringNotLike"
        variable = "dynamodb:LeadingKeys"
        values   = local.target_audit_partitions
      }
    }
  }

  dynamic "statement" {
    for_each = startswith(each.key, "target-") ? [1] : []

    content {
      sid       = "DenyOtherWrites"
      effect    = "Deny"
      actions   = ["dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem", "dynamodb:TransactWriteItems"]
      resources = [local.table_arn, "${local.table_arn}/index/*"]
    }
  }

  dynamic "statement" {
    for_each = startswith(each.key, "target-") ? [1] : []

    content {
      sid       = "Seed"
      actions   = ["s3:GetObject"]
      resources = ["${aws_s3_bucket.this["config"].arn}/seed/${var.environment}.json"]
    }
  }

  dynamic "statement" {
    for_each = startswith(each.key, "target-") ? [1] : []

    content {
      sid       = "GatewayIdentifiers"
      actions   = ["ssm:GetParameter"]
      resources = ["arn:${local.partition}:ssm:${var.region}:${var.account_id}:parameter${local.gateway_parameter}"]
    }
  }

  # A function attached to the VPC manages its own network interfaces.
  dynamic "statement" {
    for_each = each.key == "validate-knowledge" ? [1] : []

    content {
      sid = "NetworkInterfaces"
      actions = [
        "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DeleteNetworkInterface",
        "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
      ]
      resources = ["*"]
    }
  }
}

resource "aws_iam_role_policy" "connection_function" {
  for_each = local.connection_functions
  name     = "connections"
  role     = aws_iam_role.connection_function[each.key].id
  policy   = data.aws_iam_policy_document.connection_function[each.key].json
}

# -- validation functions --------------------------------------------------------------------------

resource "aws_security_group" "knowledge_validator" {
  name        = local.validator_names["knowledge"]
  description = "Knowledge connection validation function"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = local.validator_names["knowledge"] }
}

resource "aws_vpc_security_group_egress_rule" "knowledge_validator_database" {
  security_group_id            = aws_security_group.knowledge_validator.id
  description                  = "PostgreSQL to the knowledge database"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.database.id
}

resource "aws_vpc_security_group_egress_rule" "knowledge_validator_endpoints" {
  security_group_id            = aws_security_group.knowledge_validator.id
  description                  = "HTTPS to the interface VPC endpoints (Secrets Manager, logs)"
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  referenced_security_group_id = aws_security_group.endpoints.id
}

resource "aws_vpc_security_group_egress_rule" "knowledge_validator_dynamodb" {
  security_group_id = aws_security_group.knowledge_validator.id
  description       = "HTTPS to DynamoDB through the gateway endpoint"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  prefix_list_id    = aws_vpc_endpoint.gateway["dynamodb"].prefix_list_id
}

resource "aws_vpc_security_group_ingress_rule" "database_from_knowledge_validator" {
  security_group_id            = aws_security_group.database.id
  description                  = "PostgreSQL from the knowledge connection validation function"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.knowledge_validator.id
}

resource "aws_vpc_security_group_ingress_rule" "endpoints_from_knowledge_validator" {
  security_group_id            = aws_security_group.endpoints.id
  description                  = "HTTPS from the knowledge connection validation function"
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  referenced_security_group_id = aws_security_group.knowledge_validator.id
}

resource "aws_lambda_function" "validator" {
  for_each      = local.connections_enabled ? local.validators : {}
  function_name = local.validator_names[each.key]
  role          = aws_iam_role.connection_function["validate-${each.key}"].arn
  package_type  = "Image"
  image_uri     = local.control_plane_uri
  architectures = ["arm64"]
  memory_size   = 512
  timeout       = 30
  description   = "AI-DLC ${each.key} connection validation (${var.environment}), build ${var.build_id}"

  image_config {
    command = ["ai_dlc.deployment.connection_validator.handler"]
  }

  # Private database connectivity for the knowledge validator only. The provider validator
  # stays outside the VPC: it reaches provider APIs and has no route to the database.
  dynamic "vpc_config" {
    for_each = each.key == "knowledge" ? [1] : []

    content {
      subnet_ids         = [for subnet in aws_subnet.private : subnet.id]
      security_group_ids = [aws_security_group.knowledge_validator.id]
    }
  }

  environment {
    variables = {
      AIDLC_DEPLOY_VALIDATOR_SCOPE  = each.key
      AIDLC_DEPLOY_ENVIRONMENT      = var.environment
      AIDLC_DEPLOY_REGION           = var.region
      AIDLC_DEPLOY_TABLE_NAME       = local.table_name
      AIDLC_DEPLOY_SECRET_PREFIX    = var.secret_prefix
      AIDLC_DEPLOY_CONNECTION_HOSTS = join(",", var.connection_hosts)
    }
  }

  depends_on = [
    aws_iam_role_policy.connection_function,
    aws_cloudwatch_log_group.connection_function,
    aws_vpc_endpoint.interface,
    aws_vpc_endpoint.gateway,
    aws_cloudformation_stack.operational_state,
  ]
}

# Only the control plane may ask for a validation, and a validation is never retried.
resource "aws_lambda_function_event_invoke_config" "validator" {
  for_each               = aws_lambda_function.validator
  function_name          = each.value.function_name
  maximum_retry_attempts = 0
}

# -- Gateway target functions ----------------------------------------------------------------------

resource "aws_lambda_function" "gateway_target" {
  for_each      = local.tools_enabled ? local.gateway_targets : {}
  function_name = local.target_names[each.key]
  role          = aws_iam_role.connection_function["target-${each.value.slug}"].arn
  package_type  = "Image"
  image_uri     = local.control_plane_uri
  architectures = ["arm64"]
  memory_size   = 1024
  timeout       = 60
  description   = "AI-DLC ${each.key} Gateway target (${var.environment}), build ${var.build_id}"

  image_config {
    command = ["ai_dlc.deployment.gateway_target.handler"]
  }

  environment {
    variables = {
      AIDLC_DEPLOY_GATEWAY_TARGET      = each.key
      AIDLC_DEPLOY_GATEWAY_PARAMETER   = local.gateway_parameter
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
    }
  }

  depends_on = [
    aws_iam_role_policy.connection_function,
    aws_cloudwatch_log_group.connection_function,
    aws_cloudformation_stack.operational_state,
  ]
}

# The Gateway, its three targets, the one-use invocation table and the policies that let the
# agent runtimes call the Gateway and write invocation records, and the targets consume them.
resource "aws_cloudformation_stack" "enterprise_gateway" {
  count         = local.tools_enabled ? 1 : 0
  name          = "${local.name}-enterprise-gateway"
  template_body = file("${local.templates}/agentcore/gateway.json")
  capabilities  = ["CAPABILITY_IAM"]

  parameters = {
    Environment                  = var.environment
    RuntimeRoleNames             = join(",", [for capability in local.capabilities : aws_iam_role.agent[capability].name])
    JiraTargetFunctionName       = aws_lambda_function.gateway_target["Jira"].function_name
    JiraTargetRoleName           = aws_iam_role.connection_function["target-jira"].name
    ServiceNowTargetFunctionName = aws_lambda_function.gateway_target["ServiceNow"].function_name
    ServiceNowTargetRoleName     = aws_iam_role.connection_function["target-servicenow"].name
    GitTargetFunctionName        = aws_lambda_function.gateway_target["RemoteGit"].function_name
    GitTargetRoleName            = aws_iam_role.connection_function["target-git"].name
  }
}

resource "aws_ssm_parameter" "enterprise_gateway" {
  count       = local.tools_enabled ? 1 : 0
  name        = local.gateway_parameter
  description = "Identifiers of the enterprise tool Gateway, read by its target functions. Not secret."
  type        = "String"
  value = jsonencode({
    gateway_url      = local.gateway_url
    gateway_id       = local.gateway_id
    gateway_targets  = local.gateway_target_ids
    invocation_table = local.invocation_table
  })
}

check "enterprise_tools_need_durable_configuration" {
  assert {
    condition     = !var.enterprise_tools_enabled || var.configuration_store == "dynamodb"
    error_message = "enterprise_tools_enabled needs configuration_store = \"dynamodb\": connections are stored nowhere else."
  }
}

check "enterprise_tools_need_egress" {
  assert {
    condition     = !var.enterprise_tools_enabled || var.enable_nat_egress
    error_message = "enterprise_tools_enabled needs enable_nat_egress = true: the agent runtimes reach the Gateway endpoint, and clone bound repositories, over HTTPS from the private subnets."
  }
}
