# Bootstrap once as an AWS operator, into its own state. The two GitHub roles cannot
# administer this stack or provision infrastructure. Keep staging/prod identities separate.
terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  backend "s3" {}
}

variable "account_id" { type = string }
variable "region" { type = string }
variable "state_bucket" { type = string }
variable "github_owner" { type = string }
variable "github_owner_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]+$", var.github_owner_id))
    error_message = "Use the immutable numeric GitHub owner ID."
  }
}
variable "github_repository_ids" {
  type = map(string)
  validation {
    condition     = toset(keys(var.github_repository_ids)) == toset(["platform", "ui"]) && alltrue([for id in values(var.github_repository_ids) : can(regex("^[0-9]+$", id))])
    error_message = "Provide the immutable numeric platform and UI repository IDs."
  }
}
variable "create_oidc_provider" {
  type    = bool
  default = true
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { Application = "ai-dlc", Environment = "dev", ManagedBy = "terraform" }
  }
}

data "aws_partition" "current" {}
data "terraform_remote_state" "platform" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    key    = "ai-dlc-platform/dev/terraform.tfstate"
    region = var.region
  }
}
data "aws_kms_alias" "data" { name = "alias/aidlc-dev-data" }

locals {
  partition    = data.aws_partition.current.partition
  account      = var.account_id
  region       = var.region
  arn          = "arn:${local.partition}"
  config       = split("/", data.terraform_remote_state.platform.outputs.seed_uri)[2]
  console      = data.terraform_remote_state.platform.outputs.console_bucket
  distribution = data.terraform_remote_state.platform.outputs.cloudfront_distribution_id
  state        = "${local.arn}:s3:::${var.state_bucket}/ai-dlc-platform/dev/terraform.tfstate"
  marker       = "${local.arn}:s3:::${local.config}/deployments/dev.json"
  key          = data.aws_kms_alias.data.target_key_arn
  repositories = { platform = "ai-dlc-platform", ui = "ai-dlc-ui" }
  provider_arn = var.create_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : "${local.arn}:iam::${local.account}:oidc-provider/token.actions.githubusercontent.com"
  runtime      = "${local.arn}:bedrock-agentcore:${local.region}:${local.account}:runtime/aidlc_dev_*"
  lambda       = "${local.arn}:lambda:${local.region}:${local.account}:function:aidlc-dev-*"
  workload_role = [
    "${local.arn}:iam::${local.account}:role/aidlc-dev-agent-*",
    "${local.arn}:iam::${local.account}:role/aidlc-dev-control-plane",
    "${local.arn}:iam::${local.account}:role/aidlc-dev-knowledge-ingestion",
    "${local.arn}:iam::${local.account}:role/aidlc-dev-validate-*",
    "${local.arn}:iam::${local.account}:role/aidlc-dev-target-*",
  ]
}

resource "aws_iam_openid_connect_provider" "github" {
  count          = var.create_oidc_provider ? 1 : 0
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "deploy" {
  for_each             = local.repositories
  name                 = "aidlc-dev-cd-${each.key}"
  max_session_duration = 7200
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = {
        "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
        "token.actions.githubusercontent.com:sub" = "repo:${var.github_owner}@${var.github_owner_id}/${each.value}@${var.github_repository_ids[each.key]}:environment:dev"
      } }
    }]
  })
}

# The deployment principal can refresh the existing foundation and apply application
# changes. It has no GetSecretValue, database access, IAM writes or foundation writes.
# Metadata-only list/describe calls that require '*' are separated from mutations.
resource "aws_iam_role_policy" "platform" {
  role = aws_iam_role.deploy["platform"].name
  name = "dev-code-release"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = "${local.arn}:s3:::${var.state_bucket}", Condition = { StringLike = { "s3:prefix" = ["ai-dlc-platform/dev/*", "ai-dlc-platform/dev", "env:/*"] } } },
      { Effect = "Allow", Action = ["s3:GetBucketLocation"], Resource = "${local.arn}:s3:::${var.state_bucket}" },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = [local.state, "${local.state}.tflock"] },
      { Effect = "Allow", Action = ["s3:DeleteObject"], Resource = "${local.state}.tflock" },
      { Effect = "Allow", Action = ["s3:GetBucket*", "s3:GetAccelerateConfiguration", "s3:GetEncryptionConfiguration", "s3:GetLifecycleConfiguration", "s3:GetReplicationConfiguration", "s3:ListBucket", "s3:ListTagsForResource"], Resource = "${local.arn}:s3:::aidlc-dev-*" },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion", "s3:GetObjectTagging", "s3:PutObject", "s3:PutObjectTagging"], Resource = ["${local.arn}:s3:::${local.config}/seed/dev.json", "${local.arn}:s3:::${local.config}/builds/*", local.marker] },
      { Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = local.key, Condition = { StringEquals = { "kms:ViaService" = "s3.${local.region}.amazonaws.com" } } },
      { Effect = "Allow", Action = ["kms:DescribeKey", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus", "kms:ListResourceTags"], Resource = local.key },
      { Effect = "Allow", Action = ["ecr:GetAuthorizationToken", "ecr:DescribeRepositories", "kms:ListAliases", "ec2:Describe*", "cloudfront:Get*", "cloudfront:List*", "cloudfront:DescribeFunction", "cloudtrail:DescribeTrails", "cloudtrail:GetTrail*", "cloudtrail:GetEventSelectors", "cloudtrail:ListTags", "rds:Describe*", "rds:ListTagsForResource", "logs:Describe*", "logs:ListTagsForResource", "logs:ListTagsLogGroup", "cloudwatch:DescribeAlarms", "cloudwatch:ListTagsForResource", "cognito-idp:DescribeUserPool*", "cognito-idp:GetUserPoolMfaConfig", "cognito-idp:ListTagsForResource", "bedrock-agentcore:ListAgentRuntimes", "bedrock-agentcore:ListAgentRuntimeEndpoints", "ssm:DescribeParameters"], Resource = "*" },
      { Effect = "Allow", Action = ["apigateway:GET"], Resource = "${local.arn}:apigateway:${local.region}::/apis/*" },
      { Effect = "Allow", Action = ["ecr:DescribeImages", "ecr:GetLifecyclePolicy", "ecr:GetRepositoryPolicy", "ecr:ListTagsForResource", "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage"], Resource = "${local.arn}:ecr:${local.region}:${local.account}:repository/aidlc-dev/*" },
      { Effect = "Allow", Action = ["lambda:GetFunction*", "lambda:GetPolicy", "lambda:GetProvisionedConcurrencyConfig", "lambda:List*", "lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration", "lambda:InvokeFunction"], Resource = local.lambda },
      { Effect = "Allow", Action = ["bedrock-agentcore:GetAgentRuntime", "bedrock-agentcore:ListTagsForResource", "bedrock-agentcore:UpdateAgentRuntime"], Resource = [local.runtime, "${local.runtime}/*"] },
      { Effect = "Allow", Action = ["iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListRoleTags", "iam:ListAttachedRolePolicies", "iam:ListInstanceProfilesForRole"], Resource = "${local.arn}:iam::${local.account}:role/aidlc-dev-*" },
      { Effect = "Allow", Action = ["iam:PassRole"], Resource = local.workload_role, Condition = { StringEquals = { "iam:PassedToService" = ["lambda.amazonaws.com", "bedrock-agentcore.amazonaws.com"] } } },
      { Effect = "Allow", Action = ["secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy", "secretsmanager:ListSecretVersionIds"], Resource = ["${local.arn}:secretsmanager:${local.region}:${local.account}:secret:aidlc/dev/connections/*", "${local.arn}:secretsmanager:${local.region}:${local.account}:secret:aidlc/dev/ingestion/knowledge-writer/*"] },
      { Effect = "Allow", Action = ["cloudformation:DescribeStacks", "cloudformation:DescribeStackEvents", "cloudformation:GetTemplate", "cloudformation:GetStackPolicy", "cloudformation:DescribeStackResources", "cloudformation:ListStackResources"], Resource = "${local.arn}:cloudformation:${local.region}:${local.account}:stack/aidlc-dev-*/*" },
      { Effect = "Allow", Action = ["ssm:GetParameter", "ssm:ListTagsForResource"], Resource = "${local.arn}:ssm:${local.region}:${local.account}:parameter/aidlc/dev/*" },
      { Effect = "Allow", Action = ["sns:GetTopicAttributes", "sns:ListTagsForResource", "sns:GetSubscriptionAttributes"], Resource = "${local.arn}:sns:${local.region}:${local.account}:aidlc-dev-*" },
      { Effect = "Allow", Action = ["sqs:GetQueueAttributes", "sqs:GetQueueUrl", "sqs:ListQueueTags"], Resource = "${local.arn}:sqs:${local.region}:${local.account}:aidlc-dev-*" },
    ]
  })
}

resource "aws_iam_role_policy" "ui" {
  role = aws_iam_role.deploy["ui"].name
  name = "dev-console-release"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = local.marker },
      { Effect = "Allow", Action = ["kms:Decrypt"], Resource = local.key, Condition = { StringEquals = { "kms:ViaService" = "s3.${local.region}.amazonaws.com" } } },
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = "${local.arn}:s3:::${local.console}" },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${local.arn}:s3:::${local.console}/*" },
      { Effect = "Allow", Action = ["cloudfront:CreateInvalidation", "cloudfront:GetInvalidation"], Resource = "${local.arn}:cloudfront::${local.account}:distribution/${local.distribution}" },
    ]
  })
}

output "role_arns" { value = { for repo, role in aws_iam_role.deploy : repo => role.arn } }
output "platform_marker_uri" { value = "s3://${local.config}/deployments/dev.json" }
