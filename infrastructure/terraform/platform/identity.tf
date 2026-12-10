# Sign-in for prototype staging.
#
# When no approved identity provider is available, a Cognito user pool stands in through the
# same OIDC boundary the console and the platform already use: the browser runs authorization
# code + PKCE against a public client (no client secret), and every workload validates the
# resulting token itself. Self sign-up is off; an administrator creates each user. Membership
# and roles still come only from the platform's seed, never from pool groups or token claims.

resource "aws_cognito_user_pool" "staging" {
  count                    = var.create_cognito ? 1 : 0
  name                     = local.name
  deletion_protection      = "ACTIVE"
  mfa_configuration        = "OPTIONAL"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  software_token_mfa_configuration {
    enabled = true
  }

  password_policy {
    minimum_length                   = 14
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 3
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }
}

resource "aws_cognito_user_pool_domain" "staging" {
  count        = var.create_cognito ? 1 : 0
  domain       = var.cognito_domain_prefix
  user_pool_id = aws_cognito_user_pool.staging[0].id

  lifecycle {
    precondition {
      condition     = var.cognito_domain_prefix != null
      error_message = "cognito_domain_prefix is required when create_cognito is true."
    }
  }
}

resource "aws_cognito_user_pool_client" "console" {
  count                                = var.create_cognito ? 1 : 0
  name                                 = "${local.name}-console"
  user_pool_id                         = aws_cognito_user_pool.staging[0].id
  generate_secret                      = false
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = ["${local.console_origin}/signin/callback"]
  logout_urls                          = ["${local.console_origin}/signin"]
  explicit_auth_flows                  = ["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"]
  prevent_user_existence_errors        = "ENABLED"
  enable_token_revocation              = true
  access_token_validity                = 60
  id_token_validity                    = 60
  refresh_token_validity               = 12

  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "hours"
  }
}

locals {
  cognito_issuer = var.create_cognito ? "https://cognito-idp.${var.region}.amazonaws.com/${aws_cognito_user_pool.staging[0].id}" : null

  oidc_issuer        = var.create_cognito ? local.cognito_issuer : var.oidc_issuer
  oidc_jwks_uri      = var.create_cognito ? "${local.cognito_issuer}/.well-known/jwks.json" : var.oidc_jwks_uri
  oidc_discovery_url = var.create_cognito ? "${local.cognito_issuer}/.well-known/openid-configuration" : var.oidc_discovery_url
  oidc_client_id     = var.create_cognito ? aws_cognito_user_pool_client.console[0].id : var.oidc_client_id
  identity_provider  = var.create_cognito ? "cognito" : var.identity_provider_name
}

check "identity_provider_configured" {
  assert {
    condition = var.create_cognito || alltrue([
      var.oidc_issuer != null, var.oidc_jwks_uri != null,
      var.oidc_discovery_url != null, var.oidc_client_id != null,
    ])
    error_message = "With create_cognito = false, set oidc_issuer, oidc_jwks_uri, oidc_discovery_url and oidc_client_id."
  }
}
