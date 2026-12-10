terraform {
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # State location is supplied at `terraform init` time (-backend-config=...), so no account,
  # bucket or region is recorded in this repository. See docs/operations/staging-deployment.md.
  backend "s3" {}
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]

  default_tags {
    tags = {
      Application = "ai-dlc"
      Environment = var.environment
      ManagedBy   = "terraform"
      Stack       = "ai-dlc-platform"
    }
  }
}

data "aws_partition" "current" {}

locals {
  name      = "aidlc-${var.environment}"
  partition = data.aws_partition.current.partition

  capabilities = ["investigation", "change_impact", "code_analysis", "implementation", "verification"]

  # Workloads exist only once their images have been published (second apply).
  agents_enabled        = var.agent_image_digest != null
  control_plane_enabled = var.control_plane_image_digest != null && local.agents_enabled

  secret_path = "${var.secret_prefix}/${var.environment}/connections"
}
