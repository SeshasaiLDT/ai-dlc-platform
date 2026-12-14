# Knowledge ingestion: S3 intake bucket -> Lambda (container image) -> Bedrock -> pgvector.
#
# Objects created under a configured route prefix of the intake bucket invoke the function
# asynchronously. It reads that exact object version, embeds its chunks with Cohere Embed v4
# and replaces the object's rows in the knowledge database in one transaction.
#
# The function runs in the private subnets with its own security group: HTTPS to the VPC
# endpoints (Bedrock, Secrets Manager) and to S3 through the gateway endpoint, PostgreSQL to the
# knowledge database, and nothing else. It has no route to the internet. Its role can read the
# intake prefixes, the seed and one secret (the database writer), and invoke one model.
#
# Nothing is created until ingestion_routes is set; the function itself needs a published
# image (ingestion_image_digest), like the other workloads.

locals {
  ingestion_configured = length(var.ingestion_routes) > 0
  ingestion_enabled    = local.ingestion_configured && var.ingestion_image_digest != null
  ingestion_name       = "${local.name}-knowledge-ingestion"
  ingestion_image      = local.ingestion_enabled ? "${aws_ecr_repository.this["ingestion"].repository_url}@${var.ingestion_image_digest}" : null
  ingestion_prefixes   = [for route in var.ingestion_routes : route.prefix]

  # Named the way ai_dlc.deployment.ingestion.writer_secret_name derives it. Deliberately not
  # under ".../connections/", the only path agent roles may read.
  ingestion_writer_secret = "${var.secret_prefix}/${var.environment}/ingestion/knowledge-writer/${var.ingestion_connection_alias}"

  ingestion_model_arns = coalesce(var.ingestion_model_resource_arns, [
    "arn:${local.partition}:bedrock:${var.region}::foundation-model/${var.ingestion_embedding_model_id}",
  ])
}

check "ingestion_routes_do_not_overlap" {
  assert {
    condition = alltrue([
      for index, prefix in local.ingestion_prefixes : alltrue([
        for other_index, other in local.ingestion_prefixes :
        index == other_index || !startswith(other, prefix)
      ])
    ])
    error_message = "ingestion_routes prefixes must not overlap: S3 refuses overlapping notification filters, and a key must resolve to one route."
  }
}

check "retrieval_uses_the_ingested_embedding_space" {
  assert {
    condition     = !local.ingestion_configured || var.embedding_profile == var.ingestion_embedding_profile
    error_message = "embedding_profile (what agents query) differs from ingestion_embedding_profile (what ingestion writes): agents will not retrieve ingested chunks."
  }
}

# -- writer credential -------------------------------------------------------------------------
#
# Container only. scripts/deploy/platform.sh database sets the role's password and writes the
# value; Terraform never sees it.

resource "aws_secretsmanager_secret" "ingestion_writer" {
  count                   = local.ingestion_configured ? 1 : 0
  name                    = local.ingestion_writer_secret
  description             = "Knowledge database writer for the ingestion function (${var.environment}). Value managed out of band."
  kms_key_id              = aws_kms_key.data.arn
  recovery_window_in_days = 7
  tags                    = { Purpose = "knowledge-ingestion" }
}

# -- network -----------------------------------------------------------------------------------

resource "aws_security_group" "ingestion" {
  count       = local.ingestion_configured ? 1 : 0
  name        = local.ingestion_name
  description = "Knowledge ingestion function"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = local.ingestion_name }
}

resource "aws_vpc_security_group_egress_rule" "ingestion_endpoints" {
  count                        = local.ingestion_configured ? 1 : 0
  security_group_id            = aws_security_group.ingestion[0].id
  description                  = "HTTPS to the interface VPC endpoints (Bedrock, Secrets Manager)"
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  referenced_security_group_id = aws_security_group.endpoints.id
}

resource "aws_vpc_security_group_egress_rule" "ingestion_s3" {
  count             = local.ingestion_configured ? 1 : 0
  security_group_id = aws_security_group.ingestion[0].id
  description       = "HTTPS to S3 through the gateway endpoint"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  prefix_list_id    = aws_vpc_endpoint.gateway["s3"].prefix_list_id
}

resource "aws_vpc_security_group_egress_rule" "ingestion_database" {
  count                        = local.ingestion_configured ? 1 : 0
  security_group_id            = aws_security_group.ingestion[0].id
  description                  = "PostgreSQL to the knowledge database"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.database.id
}

resource "aws_vpc_security_group_ingress_rule" "database_from_ingestion" {
  count                        = local.ingestion_configured ? 1 : 0
  security_group_id            = aws_security_group.database.id
  description                  = "PostgreSQL from the ingestion function"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.ingestion[0].id
}

resource "aws_vpc_security_group_ingress_rule" "endpoints_from_ingestion" {
  count                        = local.ingestion_configured ? 1 : 0
  security_group_id            = aws_security_group.endpoints.id
  description                  = "HTTPS from the ingestion function"
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  referenced_security_group_id = aws_security_group.ingestion[0].id
}

# -- failure handling --------------------------------------------------------------------------
#
# S3 invokes asynchronously. A failed invocation is retried twice by Lambda; the event (bucket,
# key, version: never content) then lands here and raises an alarm. Replaying it is safe.

resource "aws_sqs_queue" "ingestion_failures" {
  count                     = local.ingestion_configured ? 1 : 0
  name                      = "${local.ingestion_name}-failures"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_cloudwatch_log_group" "ingestion" {
  count             = local.ingestion_configured ? 1 : 0
  name              = "/aws/lambda/${local.ingestion_name}"
  retention_in_days = var.log_retention_days
}

# -- identity ----------------------------------------------------------------------------------

resource "aws_iam_role" "ingestion" {
  count = local.ingestion_configured ? 1 : 0
  name  = local.ingestion_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

data "aws_iam_policy_document" "ingestion" {
  count = local.ingestion_configured ? 1 : 0

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.ingestion[0].arn}:*"]
  }

  # Exact versions, and only below the configured route prefixes. No list, write or delete.
  statement {
    sid       = "IntakeObjects"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = [for prefix in local.ingestion_prefixes : "${aws_s3_bucket.this["intake"].arn}/${prefix}*"]
  }

  statement {
    sid       = "Seed"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.this["config"].arn}/seed/${var.environment}.json"]
  }

  statement {
    sid       = "DataKey"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.data.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.region}.amazonaws.com", "secretsmanager.${var.region}.amazonaws.com"]
    }
  }

  statement {
    sid       = "EmbeddingModel"
    actions   = ["bedrock:InvokeModel"]
    resources = local.ingestion_model_arns
  }

  statement {
    sid       = "WriterCredential"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.ingestion_writer[0].arn]
  }

  statement {
    sid       = "FailureQueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.ingestion_failures[0].arn]
  }

  # Lambda manages the function's network interfaces in the VPC. These actions do not support
  # resource-level permissions; they grant no access to data.
  statement {
    sid = "VpcNetworkInterfaces"
    actions = [
      "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets",
      "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "ingestion" {
  count  = local.ingestion_configured ? 1 : 0
  name   = "knowledge-ingestion"
  role   = aws_iam_role.ingestion[0].id
  policy = data.aws_iam_policy_document.ingestion[0].json
}

# -- function ----------------------------------------------------------------------------------

resource "aws_lambda_function" "ingestion" {
  count                          = local.ingestion_enabled ? 1 : 0
  function_name                  = local.ingestion_name
  role                           = aws_iam_role.ingestion[0].arn
  package_type                   = "Image"
  image_uri                      = local.ingestion_image
  architectures                  = ["arm64"]
  memory_size                    = 1024
  timeout                        = var.ingestion_timeout_seconds
  reserved_concurrent_executions = var.ingestion_reserved_concurrency
  description                    = "AI-DLC knowledge ingestion (${var.environment}), build ${var.build_id}"

  vpc_config {
    subnet_ids         = [for subnet in aws_subnet.private : subnet.id]
    security_group_ids = [aws_security_group.ingestion[0].id]
  }

  environment {
    variables = {
      AIDLC_INGEST_ENVIRONMENT         = var.environment
      AIDLC_INGEST_BUILD_ID            = var.build_id
      AIDLC_INGEST_REGION              = var.region
      AIDLC_INGEST_INTAKE_BUCKET       = aws_s3_bucket.this["intake"].id
      AIDLC_INGEST_ROUTES              = jsonencode(var.ingestion_routes)
      AIDLC_INGEST_SEED_URI            = local.seed_uri
      AIDLC_INGEST_SECRET_PREFIX       = var.secret_prefix
      AIDLC_INGEST_CONNECTION_ALIAS    = var.ingestion_connection_alias
      AIDLC_INGEST_EMBEDDING_MODEL_ID  = var.ingestion_embedding_model_id
      AIDLC_INGEST_EMBEDDING_PROFILE   = var.ingestion_embedding_profile
      AIDLC_INGEST_CHUNK_CHARS         = tostring(var.ingestion_limits.chunk_chars)
      AIDLC_INGEST_CHUNK_OVERLAP_CHARS = tostring(var.ingestion_limits.chunk_overlap_chars)
      AIDLC_INGEST_MAX_OBJECT_BYTES    = tostring(var.ingestion_limits.max_object_bytes)
      AIDLC_INGEST_MAX_CHUNKS          = tostring(var.ingestion_limits.max_chunks)
      AIDLC_INGEST_EMBED_BATCH_SIZE    = tostring(var.ingestion_limits.embed_batch_size)
    }
  }

  depends_on = [
    aws_iam_role_policy.ingestion,
    aws_cloudwatch_log_group.ingestion,
    aws_vpc_endpoint.interface,
    aws_vpc_endpoint.gateway,
  ]
}

resource "aws_lambda_function_event_invoke_config" "ingestion" {
  count                        = local.ingestion_enabled ? 1 : 0
  function_name                = aws_lambda_function.ingestion[0].function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 3600

  destination_config {
    on_failure {
      destination = aws_sqs_queue.ingestion_failures[0].arn
    }
  }
}

# Only S3, only this bucket, only this account may invoke the function.
resource "aws_lambda_permission" "ingestion_from_intake" {
  count          = local.ingestion_enabled ? 1 : 0
  statement_id   = "AllowIntakeBucket"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.ingestion[0].function_name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.this["intake"].arn
  source_account = var.account_id
}

resource "aws_s3_bucket_notification" "intake" {
  count  = local.ingestion_enabled ? 1 : 0
  bucket = aws_s3_bucket.this["intake"].id

  dynamic "lambda_function" {
    for_each = toset(local.ingestion_prefixes)

    content {
      lambda_function_arn = aws_lambda_function.ingestion[0].arn
      events              = ["s3:ObjectCreated:*"]
      filter_prefix       = lambda_function.value
    }
  }

  depends_on = [aws_lambda_permission.ingestion_from_intake]
}

# -- alarms ------------------------------------------------------------------------------------

resource "aws_cloudwatch_metric_alarm" "ingestion_failures" {
  count               = local.ingestion_configured ? 1 : 0
  alarm_name          = "${local.ingestion_name}-failed-events"
  alarm_description   = "An upload could not be ingested after retries; its event is in the failure queue. Runbook: docs/operations/knowledge-ingestion.md#failures"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.ingestion_failures[0].name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

# Rejected uploads (unknown prefix, unsupported type, too large) are not retried and never
# reach the failure queue. They are counted from the function's structured log instead.
resource "aws_cloudwatch_log_metric_filter" "ingestion_rejected" {
  count          = local.ingestion_configured ? 1 : 0
  name           = "${local.ingestion_name}-rejected"
  log_group_name = aws_cloudwatch_log_group.ingestion[0].name
  pattern        = "{ $.message = \"knowledge.ingestion\" && $.outcome = \"rejected\" }"

  metric_transformation {
    name      = "RejectedObjects"
    namespace = "AIDLC/${var.environment}/KnowledgeIngestion"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "ingestion_rejected" {
  count               = local.ingestion_configured ? 1 : 0
  alarm_name          = "${local.ingestion_name}-rejected-uploads"
  alarm_description   = "An upload to the intake bucket was rejected and not ingested. Runbook: docs/operations/knowledge-ingestion.md#failures"
  namespace           = "AIDLC/${var.environment}/KnowledgeIngestion"
  metric_name         = "RejectedObjects"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}
