# Existing CloudFormation templates, each deployed as exactly one stack owned by this module.
#
# The templates stay generated from Python (infrastructure/*/generate.py) and remain the single
# definition of the operational-state table, the alarms and dashboard, and the enterprise
# gateway. Terraform supplies parameters and owns the stack; it never redefines a resource a
# template defines.

locals {
  table_name      = "${local.name}-operational-state"
  table_arn       = "arn:${local.partition}:dynamodb:${var.region}:${var.account_id}:table/${local.table_name}"
  templates       = "${path.module}/../.."
  dashboard_name  = "${local.name}-platform"
  gateway_enabled = var.enterprise_gateway != null
}

resource "aws_cloudformation_stack" "operational_state" {
  name          = "${local.name}-operational-state"
  template_body = file("${local.templates}/dynamodb/operational-state-table.json")
  parameters    = { TableName = local.table_name }
}

resource "aws_sns_topic" "alarms" {
  name = "${local.name}-alarms"
  # Not the AWS-managed SNS key: CloudWatch cannot use it, and alarms would be silent.
  kms_master_key_id = aws_kms_key.data.arn
}

resource "aws_sns_topic_subscription" "alarm_email" {
  count     = var.alarm_email == null ? 0 : 1
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

resource "aws_cloudformation_stack" "observability" {
  name          = "${local.name}-observability"
  template_body = file("${local.templates}/observability/alarms.json")

  parameters = {
    AlarmTopicArn = aws_sns_topic.alarms.arn
    DashboardName = local.dashboard_name
  }
}

resource "aws_cloudformation_stack" "enterprise_gateway" {
  count         = local.gateway_enabled ? 1 : 0
  name          = "${local.name}-enterprise-gateway"
  template_body = file("${local.templates}/agentcore/gateway.json")
  capabilities  = ["CAPABILITY_IAM"]

  parameters = {
    Environment                  = var.environment
    RuntimeRoleName              = var.enterprise_gateway.runtime_role_name
    JiraTargetFunctionName       = var.enterprise_gateway.jira_function
    JiraTargetRoleName           = var.enterprise_gateway.jira_role
    ServiceNowTargetFunctionName = var.enterprise_gateway.servicenow_function
    ServiceNowTargetRoleName     = var.enterprise_gateway.servicenow_role
    GitTargetFunctionName        = var.enterprise_gateway.git_function
    GitTargetRoleName            = var.enterprise_gateway.git_role
  }
}

# Platform alarms cover the application's own signals. These cover the hosting layer.

resource "aws_cloudwatch_metric_alarm" "control_plane_errors" {
  count               = local.control_plane_enabled ? 1 : 0
  alarm_name          = "${local.name}-control-plane-errors"
  alarm_description   = "Control-plane function errors, including failed detached drives. Runbook: docs/operations/runbooks.md#failed-deployment"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = local.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "control_plane_duration" {
  count               = local.control_plane_enabled ? 1 : 0
  alarm_name          = "${local.name}-control-plane-near-timeout"
  alarm_description   = "An invocation ran close to the 15-minute function limit. Runbook: docs/operations/runbooks.md#stuck-tasks"
  namespace           = "AWS/Lambda"
  metric_name         = "Duration"
  dimensions          = { FunctionName = local.function_name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 840000
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "api_5xx" {
  alarm_name          = "${local.name}-api-5xx"
  alarm_description   = "Platform API returned server errors. Runbook: docs/operations/runbooks.md#failed-deployment"
  namespace           = "AWS/ApiGateway"
  metric_name         = "5xx"
  dimensions          = { ApiId = aws_apigatewayv2_api.platform.id }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "database_capacity" {
  alarm_name          = "${local.name}-knowledge-db-capacity"
  alarm_description   = "Knowledge database at its capacity ceiling. Runbook: docs/operations/runbooks.md#model-or-tool-outage"
  namespace           = "AWS/RDS"
  metric_name         = "ACUUtilization"
  dimensions          = { DBClusterIdentifier = aws_rds_cluster.knowledge.cluster_identifier }
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 3
  threshold           = 90
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

# -- AWS control-plane audit ---------------------------------------------------------------------
#
# Who changed the infrastructure and who read a secret. The application's own audit trail
# (user -> initiative -> task -> agent -> tool -> artifact) is separate and lives in DynamoDB.

data "aws_iam_policy_document" "audit_bucket" {
  statement {
    sid       = "CloudTrailAclCheck"
    actions   = ["s3:GetBucketAcl"]
    resources = [aws_s3_bucket.this["audit"].arn]

    principals {
      type        = "Service"
      identifiers = ["cloudtrail.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceArn"
      values   = [local.trail_arn]
    }
  }

  statement {
    sid       = "CloudTrailWrite"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.this["audit"].arn}/AWSLogs/${var.account_id}/*"]

    principals {
      type        = "Service"
      identifiers = ["cloudtrail.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceArn"
      values   = [local.trail_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "s3:x-amz-acl"
      values   = ["bucket-owner-full-control"]
    }
  }

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.this["audit"].arn, "${aws_s3_bucket.this["audit"].arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

locals {
  trail_name = "${local.name}-audit"
  trail_arn  = "arn:${local.partition}:cloudtrail:${var.region}:${var.account_id}:trail/${local.trail_name}"
}

resource "aws_s3_bucket_policy" "audit" {
  bucket     = aws_s3_bucket.this["audit"].id
  policy     = data.aws_iam_policy_document.audit_bucket.json
  depends_on = [aws_s3_bucket_public_access_block.this]
}

resource "aws_cloudtrail" "audit" {
  count                         = var.create_cloudtrail ? 1 : 0
  name                          = local.trail_name
  s3_bucket_name                = aws_s3_bucket.this["audit"].id
  include_global_service_events = true
  is_multi_region_trail         = false
  enable_log_file_validation    = true
  depends_on                    = [aws_s3_bucket_policy.audit]
}
