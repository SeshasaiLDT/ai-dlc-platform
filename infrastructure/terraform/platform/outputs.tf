output "console_url" {
  description = "Where the console is served."
  value       = local.console_origin
}

output "cloudfront_domain_name" {
  description = "Target for the DNS record of `hostname` (CNAME/alias). DNS is changed by its owner, not here."
  value       = aws_cloudfront_distribution.console.domain_name
}

output "cloudfront_distribution_id" {
  value = aws_cloudfront_distribution.console.id
}

output "console_bucket" {
  description = "Bucket the console build is published to."
  value       = aws_s3_bucket.this["ui"].id
}

output "image_repositories" {
  description = "Repositories to publish the control-plane and agent images to."
  value       = { for key, repository in aws_ecr_repository.this : key => repository.repository_url }
}

output "console_build_environment" {
  description = "Vite variables for the console build. None is a secret: the client is public (PKCE)."
  value = {
    VITE_OIDC_AUTHORITY = local.oidc_issuer
    VITE_OIDC_CLIENT_ID = local.oidc_client_id
    VITE_OIDC_SCOPE     = "openid email profile"
    VITE_PLATFORM_URL   = "/invocations"
  }
}

output "user_pool_id" {
  description = "Cognito user pool (prototype staging), for creating users."
  value       = var.create_cognito ? aws_cognito_user_pool.staging[0].id : null
}

output "api_endpoint" {
  value = aws_apigatewayv2_api.platform.api_endpoint
}

output "control_plane_function" {
  value = local.control_plane_enabled ? local.function_name : null
}

output "connection_functions" {
  description = "The functions that hold provider credentials: validators and Gateway targets."
  value = {
    validators      = { for scope, function in aws_lambda_function.validator : scope => function.function_name }
    gateway_targets = { for target, function in aws_lambda_function.gateway_target : target => function.function_name }
  }
}

output "enterprise_gateway" {
  description = "The enterprise tool Gateway, when enterprise_tools_enabled."
  value = local.tools_enabled ? {
    url              = local.gateway_url
    id               = local.gateway_id
    targets          = local.gateway_target_ids
    invocation_table = local.invocation_table
  } : null
}

output "agent_runtimes" {
  description = "Capability -> AgentCore runtime ID and deployed version."
  value = {
    for capability, runtime in aws_bedrockagentcore_agent_runtime.agent :
    capability => { id = runtime.agent_runtime_id, version = runtime.agent_runtime_version }
  }
}

output "knowledge_database" {
  description = "Inputs for scripts/deploy/bootstrap-database.sh. ARNs only; no credential is output."
  value = {
    cluster_arn       = aws_rds_cluster.knowledge.arn
    master_secret_arn = aws_rds_cluster.knowledge.master_user_secret[0].secret_arn
    database          = aws_rds_cluster.knowledge.database_name
    reader_secret_ids = [for key, secret in aws_secretsmanager_secret.connection : secret.name if startswith(key, "knowledge/")]
    # Null until ingestion_routes is set: the database command then skips the writer.
    writer_secret_id = one(aws_secretsmanager_secret.ingestion_writer[*].name)
  }
}

output "knowledge_ingestion" {
  description = "Where to upload, what runs, and where failed events go. Null values until ingestion is configured and its image is published."
  value = {
    intake_bucket   = try(aws_s3_bucket.this["intake"].id, null)
    prefixes        = local.ingestion_prefixes
    function        = local.ingestion_enabled ? local.ingestion_name : null
    log_group       = one(aws_cloudwatch_log_group.ingestion[*].name)
    failure_queue   = one(aws_sqs_queue.ingestion_failures[*].url)
    embedding_model = var.ingestion_embedding_model_id
  }
}

output "seed_uri" {
  value = local.seed_uri
}

output "build_id" {
  description = "Build identity currently described by this configuration."
  value       = var.build_id
}

output "alarm_topic_arn" {
  value = aws_sns_topic.alarms.arn
}

output "dashboard_name" {
  value = local.dashboard_name
}
