# Encryption key, object storage, connection-secret containers and the seed document.

resource "aws_kms_key" "data" {
  description             = "${local.name} data at rest: payloads, artifacts, configuration, secrets, database"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy                  = data.aws_iam_policy_document.data_key.json
}

# The account's own IAM policies decide who may use the key (the default key policy), plus
# CloudWatch, which cannot publish an alarm to an encrypted topic without a grant here.
data "aws_iam_policy_document" "data_key" {
  statement {
    sid       = "AccountIamPolicies"
    actions   = ["kms:*"]
    resources = ["*"]

    principals {
      type        = "AWS"
      identifiers = ["arn:${local.partition}:iam::${var.account_id}:root"]
    }
  }

  statement {
    sid       = "AlarmNotifications"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
    resources = ["*"]

    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

resource "aws_kms_alias" "data" {
  name          = "alias/${local.name}-data"
  target_key_id = aws_kms_key.data.key_id
}

locals {
  buckets = merge(
    {
      ui      = "console build, served only through CloudFront"
      payload = "large operational-state payloads"
      config  = "trusted deployment seed"
      audit   = "CloudTrail log files"
    },
    { for alias in var.artifact_bucket_aliases : "artifact-${alias}" => "artifact store '${alias}'" },
    length(var.ingestion_routes) > 0 ? { intake = "knowledge ingestion intake for code and documents" } : {},
  )
  # The console bucket is read by CloudFront and the audit bucket is written by CloudTrail;
  # neither can use this key without extra grants, so both use S3-managed encryption and have
  # their own bucket policies (edge.tf, observability.tf).
  service_buckets = ["ui", "audit"]
  kms_buckets     = { for key, value in local.buckets : key => value if !contains(local.service_buckets, key) }
}

resource "aws_s3_bucket" "this" {
  for_each      = local.buckets
  bucket_prefix = "${local.name}-${each.key}-"
  tags          = { Purpose = each.value }
}

resource "aws_s3_bucket_public_access_block" "this" {
  for_each                = aws_s3_bucket.this
  bucket                  = each.value.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "this" {
  for_each = aws_s3_bucket.this
  bucket   = each.value.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "this" {
  for_each = aws_s3_bucket.this
  bucket   = each.value.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "kms" {
  for_each = local.kms_buckets
  bucket   = aws_s3_bucket.this[each.key].id

  rule {
    bucket_key_enabled = true

    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.data.arn
    }
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "service" {
  for_each = toset(local.service_buckets)
  bucket   = aws_s3_bucket.this[each.key].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

data "aws_iam_policy_document" "tls_only" {
  for_each = local.kms_buckets

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.this[each.key].arn, "${aws_s3_bucket.this[each.key].arn}/*"]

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

resource "aws_s3_bucket_policy" "tls_only" {
  for_each   = local.kms_buckets
  bucket     = aws_s3_bucket.this[each.key].id
  policy     = data.aws_iam_policy_document.tls_only[each.key].json
  depends_on = [aws_s3_bucket_public_access_block.this]
}

# -- seed --------------------------------------------------------------------------------------

resource "aws_s3_object" "seed" {
  count        = var.seed_file == null ? 0 : 1
  bucket       = aws_s3_bucket.this["config"].id
  key          = "seed/${var.environment}.json"
  source       = var.seed_file
  source_hash  = filemd5(var.seed_file)
  content_type = "application/json"
}

locals {
  seed_uri = "s3://${aws_s3_bucket.this["config"].id}/seed/${var.environment}.json"
}

# -- connection secrets ------------------------------------------------------------------------
#
# Terraform owns the container and its name; it never sees a value. Values are written by the
# operator (scripts/deploy/bootstrap-database.sh for the knowledge reader) or by the owner of
# the external system. The name is derived the same way ai_dlc.application.secrets derives it.

locals {
  connection_secrets = merge([
    for type, aliases in var.connection_secrets : {
      for alias in aliases : "${type}/${alias}" => { type = type, alias = alias }
    }
  ]...)
}

resource "aws_secretsmanager_secret" "connection" {
  for_each                = local.connection_secrets
  name                    = "${local.secret_path}/${each.key}"
  description             = "Connection '${each.value.alias}' (${each.value.type}) for ${var.environment}. Value managed out of band."
  kms_key_id              = aws_kms_key.data.arn
  recovery_window_in_days = 7
  tags                    = { BindingType = each.value.type }
}
