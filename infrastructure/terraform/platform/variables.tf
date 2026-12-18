# -- where -------------------------------------------------------------------------------------

variable "account_id" {
  description = "AWS account this stack may be applied to. Any other account is refused."
  type        = string

  validation {
    condition     = can(regex("^\\d{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account ID."
  }
}

variable "region" {
  description = "AWS region. Must offer Bedrock AgentCore Runtime and the chosen models."
  type        = string
}

variable "environment" {
  description = "Environment name. Also the resource-resolution environment of Resource Bindings and secrets."
  type        = string
  default     = "staging"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.environment))
    error_message = "environment must be lowercase letters, digits and hyphens (2-21 characters)."
  }
}

# -- what build --------------------------------------------------------------------------------

variable "build_id" {
  description = "Identity of the platform build being deployed: the full commit SHA on develop."
  type        = string
  default     = "unknown"
}

variable "control_plane_image_digest" {
  description = "sha256:... digest of the control-plane image in this stack's repository. Null until published."
  type        = string
  default     = null

  validation {
    condition     = var.control_plane_image_digest == null || can(regex("^sha256:[0-9a-f]{64}$", var.control_plane_image_digest))
    error_message = "Images are deployed by digest (sha256:<64 hex>), never by tag."
  }
}

variable "agent_image_digest" {
  description = "sha256:... digest of the capability-agent image in this stack's repository. Null until published."
  type        = string
  default     = null

  validation {
    condition     = var.agent_image_digest == null || can(regex("^sha256:[0-9a-f]{64}$", var.agent_image_digest))
    error_message = "Images are deployed by digest (sha256:<64 hex>), never by tag."
  }
}

variable "seed_file" {
  description = "Path to the rendered seed document (output of `python -m ai_dlc.deployment.seed`). Null uploads nothing."
  type        = string
  default     = null
}

# -- browser entry point -----------------------------------------------------------------------

variable "hostname" {
  description = "Custom hostname for the console (for example console.staging.example.org). Null uses the CloudFront domain."
  type        = string
  default     = null
}

variable "acm_certificate_arn" {
  description = "ACM certificate in us-east-1 covering `hostname`. Required when hostname is set. DNS is not managed here."
  type        = string
  default     = null
}

variable "web_acl_arn" {
  description = "Optional WAFv2 web ACL (CLOUDFRONT scope) to attach to the distribution."
  type        = string
  default     = null
}

# -- identity ----------------------------------------------------------------------------------

variable "create_cognito" {
  description = "Create a Cognito user pool for prototype staging. Set false and supply oidc_* for an approved provider."
  type        = bool
  default     = true
}

variable "cognito_domain_prefix" {
  description = "Hosted-UI domain prefix for the Cognito pool (globally unique per region). Required when create_cognito is true."
  type        = string
  default     = null
}

variable "oidc_issuer" {
  description = "Issuer URL of an existing OIDC provider (create_cognito = false)."
  type        = string
  default     = null
}

variable "oidc_jwks_uri" {
  description = "JWKS URL of an existing OIDC provider (create_cognito = false)."
  type        = string
  default     = null
}

variable "oidc_discovery_url" {
  description = "OpenID discovery URL of an existing OIDC provider (create_cognito = false)."
  type        = string
  default     = null
}

variable "oidc_client_id" {
  description = "Client ID (audience) the console signs in with at an existing OIDC provider (create_cognito = false)."
  type        = string
  default     = null
}

variable "identity_provider_name" {
  description = "Provider name recorded on principals. Memberships in the seed are keyed by it."
  type        = string
  default     = "oidc"
}

# -- secrets and bindings ----------------------------------------------------------------------

variable "secret_prefix" {
  description = "First path segment of connection secrets: <prefix>/<environment>/connections/<type>/<alias>."
  type        = string
  default     = "aidlc"
}

variable "connection_secrets" {
  description = <<-EOT
    Connection aliases to create empty secret containers for, by Resource Binding type
    (knowledge, jira, servicenow, git-repository). Values are written out of band and never
    pass through Terraform. The aliases must match the connection_alias of the seed's bindings.
  EOT
  type        = map(list(string))
  default     = { knowledge = ["shared-vector"] }

  validation {
    condition = alltrue([
      for type, aliases in var.connection_secrets :
      contains(["knowledge", "jira", "servicenow", "git-repository"], type)
      && alltrue([for alias in aliases : can(regex("^[a-z][a-z0-9-]{0,79}$", alias))])
    ])
    error_message = "Types are knowledge, jira, servicenow or git-repository; aliases are lowercase names, never endpoints."
  }
}

variable "agent_secret_types" {
  description = <<-EOT
    Binding types whose connection secrets each capability agent may read. Nothing else is
    readable. Add "git-repository" to a capability (normally implementation) for it to clone
    bound repositories into a workspace with the connection's credential.
  EOT
  type        = map(list(string))
  default = {
    investigation  = ["knowledge"]
    change_impact  = ["knowledge"]
    code_analysis  = ["knowledge"]
    implementation = ["knowledge"]
    verification   = ["knowledge"]
  }
}

# -- administered configuration ------------------------------------------------------------------

variable "configuration_store" {
  description = <<-EOT
    Where initiatives, memberships, Resource Bindings, connections and model deployments live.
    "seed": read-only, from the seed file (administration, connections and model configuration
    answer 503). "dynamodb": durable in the operational table and administered through the
    console; the seed then only creates records that do not exist yet.
  EOT
  type        = string
  default     = "seed"

  validation {
    condition     = contains(["seed", "dynamodb"], var.configuration_store)
    error_message = "configuration_store is seed or dynamodb."
  }
}

variable "platform_admins" {
  description = <<-EOT
    Identity-provider subject IDs (the token's sub claim) of the first platform administrators.
    This is the explicit administrator bootstrap: nobody else can add connections, register
    model deployments or onboard an initiative. Required with configuration_store = "dynamodb".
  EOT
  type        = list(string)
  default     = []

  validation {
    condition     = length(var.platform_admins) <= 20 && alltrue([for subject in var.platform_admins : can(regex("^[^\\s,]{1,256}$", subject))])
    error_message = "At most 20 subject IDs, without spaces or commas."
  }
}

variable "connection_hosts" {
  description = <<-EOT
    DNS names (or parent domains) a connection's URL may point at, for example
    ["github.corp.example"]. Each provider's own service (api.github.com, gitlab.com,
    api.bitbucket.org, <tenant>.atlassian.net, <tenant>.service-now.com) is always allowed for
    that provider; list only self-hosted instances here. Any other host is refused.
  EOT
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for host in var.connection_hosts : can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", host))])
    error_message = "Hosts are lowercase DNS names, not URLs."
  }
}

variable "artifact_bucket_aliases" {
  description = "Artifact-store bucket aliases used by Resource Bindings. Each gets a private bucket."
  type        = list(string)
  default     = ["artifacts"]
}

# -- models ------------------------------------------------------------------------------------

variable "model_resource_arns" {
  description = "Bedrock foundation-model and inference-profile ARNs the agents may invoke. Must cover the seed's model deployments."
  type        = list(string)
  default     = []
}

variable "embedding_model_id" {
  description = "Bedrock embedding model for retrieval queries. Must match the model that embedded the stored chunks."
  type        = string
  default     = "amazon.titan-embed-text-v2:0"
}

variable "embedding_dimensions" {
  type    = number
  default = 1024
}

variable "embedding_profile" {
  description = "Name of the embedding space; rows written under another profile are never compared."
  type        = string
  default     = "titan-v2-1024"
}

variable "retrieval_mode" {
  description = "Knowledge retrieval: \"semantic\" (vector search only) or \"hybrid\" (vector search and BM25, fused). Hybrid needs infrastructure/database/knowledge-lexical.sql applied first (scripts/deploy/platform.sh database)."
  type        = string
  default     = "semantic"

  validation {
    condition     = contains(["semantic", "hybrid"], var.retrieval_mode)
    error_message = "retrieval_mode is \"semantic\" or \"hybrid\"."
  }
}

variable "rerank_model_arn" {
  description = "Bedrock reranking model for hybrid retrieval, for example arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0. Empty: no reranking, no Rerank permission and no bedrock-agent-runtime endpoint."
  type        = string
  default     = ""

  validation {
    condition     = var.rerank_model_arn == "" || can(regex("^arn:aws[a-z-]*:bedrock:[a-z0-9-]+:([0-9]{12})?:(foundation-model|inference-profile|application-inference-profile)/[A-Za-z0-9.:_-]+$", var.rerank_model_arn))
    error_message = "rerank_model_arn must be a Bedrock foundation-model or inference-profile ARN."
  }
}

variable "retrieval_settings" {
  description = "Bounds for hybrid retrieval; anything left out keeps the application default. Keys: candidates_per_leg (30), rerank_candidates (20), rrf_k (60), budget_ms (8000), rerank_timeout_ms (3000), rerank_document_chars (4000), rerank_input_chars (60000), lexical_timeout_ms (3000), lexical_max_terms (32), embedding_timeout_ms (3000), stage_workers (8), stage_queue (8)."
  type        = map(number)
  default     = {}
}

# -- knowledge ingestion -----------------------------------------------------------------------

variable "ingestion_routes" {
  description = <<-EOT
    Intake prefixes and the logical source each one feeds. This is the only thing that decides
    where an uploaded object is attributed: object content and metadata never do. Each route
    must be backed by the seed (initiative, enabled knowledge source, its Resource Binding and,
    for code, one of the initiative's repositories) or the function refuses to start.
    Empty creates no ingestion resources.
  EOT
  type = list(object({
    prefix              = string
    initiative_id       = string
    knowledge_source_id = string
    source_class        = string
    repository          = optional(string)
  }))
  default = []

  validation {
    condition = alltrue([
      for route in var.ingestion_routes :
      can(regex("^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*/$", route.prefix))
      && contains(["code", "functional_concept", "design_document", "release_note", "runbook", "other"], route.source_class)
      && (route.source_class == "code") == (route.repository != null)
    ])
    error_message = "A route prefix is a relative path ending in '/'; source_class is one of the knowledge source classes; code routes (and only code routes) name a repository."
  }
}

variable "ingestion_image_digest" {
  description = "sha256:... digest of the ingestion image in this stack's repository. Null until published."
  type        = string
  default     = null

  validation {
    condition     = var.ingestion_image_digest == null || can(regex("^sha256:[0-9a-f]{64}$", var.ingestion_image_digest))
    error_message = "Images are deployed by digest (sha256:<64 hex>), never by tag."
  }
}

variable "ingestion_connection_alias" {
  description = "The knowledge connection alias whose database the ingestion function writes to. Every route's Resource Binding must use it."
  type        = string
  default     = "shared-vector"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,79}$", var.ingestion_connection_alias))
    error_message = "A connection alias is a lowercase name, never an endpoint."
  }
}

variable "ingestion_embedding_model_id" {
  description = "Bedrock model that embeds ingested chunks. The function speaks the Cohere Embed v4 request and response only."
  type        = string
  default     = "cohere.embed-v4:0"
}

variable "ingestion_embedding_profile" {
  description = "Embedding space the ingested rows are written under. Agents retrieve them only when embedding_profile is the same."
  type        = string
  default     = "cohere-embed-v4-1024"
}

variable "ingestion_model_resource_arns" {
  description = "Bedrock ARNs the ingestion function may invoke. Null allows exactly the foundation model named by ingestion_embedding_model_id in this region. Set it when the model is reached through an inference profile."
  type        = list(string)
  default     = null
}

variable "ingestion_limits" {
  description = "Bounds on one ingestion. Sizes are characters; embed_batch_size is at most 96 (the model's limit)."
  type = object({
    chunk_chars         = optional(number, 2000)
    chunk_overlap_chars = optional(number, 200)
    max_object_bytes    = optional(number, 1048576)
    max_chunks          = optional(number, 500)
    embed_batch_size    = optional(number, 48)
  })
  default = {}

  validation {
    condition     = var.ingestion_limits.embed_batch_size >= 1 && var.ingestion_limits.embed_batch_size <= 96
    error_message = "embed_batch_size must be between 1 and 96."
  }
}

variable "ingestion_timeout_seconds" {
  description = "Function timeout. 45 seconds of it are reserved for the database publish."
  type        = number
  default     = 300
}

variable "ingestion_reserved_concurrency" {
  description = "Most ingestions running at once: bounds database connections and Bedrock request rate. Lambda refuses a reservation that leaves the account fewer than 10 unreserved executions; -1 reserves nothing."
  type        = number
  default     = 4

  validation {
    condition     = var.ingestion_reserved_concurrency == -1 || (var.ingestion_reserved_concurrency >= 1 && var.ingestion_reserved_concurrency <= 50)
    error_message = "ingestion_reserved_concurrency is -1 (no reservation) or between 1 and 50."
  }
}

# -- network -----------------------------------------------------------------------------------

variable "vpc_cidr" {
  type    = string
  default = "10.42.0.0/16"
}

variable "availability_zone_count" {
  description = "Availability zones to span (2 or 3). AgentCore VPC mode supports specific zones; check the region."
  type        = number
  default     = 2
}

variable "enable_nat_egress" {
  description = <<-EOT
    Give agent subnets a route to the internet through a NAT gateway. Needed to read the
    identity provider's signing keys and, later, to reach Git, Jira and ServiceNow. With
    false, agents reach only the AWS services that have VPC endpoints here.
  EOT
  type        = bool
  default     = true
}

# -- database ----------------------------------------------------------------------------------

variable "db_engine_version" {
  description = "Aurora PostgreSQL version. 16.8+ or 17.4+ ships pgvector 0.8 (iterative index scans)."
  type        = string
  default     = "16.9"
}

variable "db_min_capacity" {
  description = "Aurora Serverless v2 minimum ACUs. 0 pauses when idle (first query after a pause is slow)."
  type        = number
  default     = 0.5
}

variable "db_max_capacity" {
  type    = number
  default = 2
}

variable "db_deletion_protection" {
  type    = bool
  default = true
}

# -- operations --------------------------------------------------------------------------------

variable "alarm_email" {
  description = "Optional address subscribed to the alarm topic (confirmation required by the recipient)."
  type        = string
  default     = null
}

variable "create_cloudtrail" {
  description = "Create a CloudTrail trail for this account's management events and reads of connection secrets. Set false when an organization trail already covers the account."
  type        = bool
  default     = true
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "enterprise_tools_enabled" {
  description = <<-EOT
    Deploy the AgentCore Gateway, its Jira, ServiceNow and Git target functions and the
    one-use invocation table, and connect the agent runtimes to them. Needs
    configuration_store = "dynamodb" and enable_nat_egress = true. Off, agents have no
    enterprise tools and every such call fails closed.
  EOT
  type        = bool
  default     = false
}

variable "enterprise_gateway_url" {
  description = "The Gateway's MCP endpoint, if it differs from the one derived from its identifier."
  type        = string
  default     = null

  validation {
    condition     = var.enterprise_gateway_url == null || can(regex("^https://", var.enterprise_gateway_url))
    error_message = "The Gateway URL is an https:// URL."
  }
}
