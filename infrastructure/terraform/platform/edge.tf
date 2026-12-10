# One origin for the browser: CloudFront serves the console from a private bucket and routes
# /invocations to the platform API, so the console calls the API same-origin and no CORS
# configuration or cross-site credential is involved.

locals {
  console_origin = "https://${var.hostname != null ? var.hostname : aws_cloudfront_distribution.console.domain_name}"

  # AWS-managed CloudFront policies.
  cache_optimized     = "658327ea-f89d-4fab-a63d-7e88639e58f6"
  cache_disabled      = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
  all_viewer_no_host  = "b689b0a8-53d0-40ab-baf2-68738e2966ac"
  identity_hosts      = var.create_cognito ? "https://cognito-idp.${var.region}.amazonaws.com https://${coalesce(var.cognito_domain_prefix, "unset")}.auth.${var.region}.amazoncognito.com" : coalesce(var.oidc_issuer, "")
  content_security    = "default-src 'self'; connect-src 'self' ${local.identity_hosts}; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self' ${local.identity_hosts}; object-src 'none'"
  api_origin_hostname = replace(aws_apigatewayv2_api.platform.api_endpoint, "https://", "")
}

resource "aws_cloudfront_origin_access_control" "console" {
  name                              = "${local.name}-console"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

resource "aws_cloudfront_response_headers_policy" "console" {
  name = "${local.name}-console"

  security_headers_config {
    content_security_policy {
      content_security_policy = local.content_security
      override                = true
    }

    strict_transport_security {
      access_control_max_age_sec = 31536000
      include_subdomains         = true
      override                   = true
    }

    content_type_options {
      override = true
    }

    frame_options {
      frame_option = "DENY"
      override     = true
    }

    referrer_policy {
      referrer_policy = "no-referrer"
      override        = true
    }
  }
}

# Client-side routes: a console path that names no file is the single-page application. This
# runs only on the console behaviour, so API answers (including 403 and 404) reach the browser
# unchanged; a distribution-wide error page would replace them with HTML.
resource "aws_cloudfront_function" "console_routes" {
  name    = "${local.name}-console-routes"
  runtime = "cloudfront-js-2.0"
  comment = "Serve index.html for client-side routes"
  publish = true
  code    = <<-JS
    function handler(event) {
      var request = event.request;
      var last = request.uri.substring(request.uri.lastIndexOf('/') + 1);
      if (last.indexOf('.') === -1) {
        request.uri = '/index.html';
      }
      return request;
    }
  JS
}

resource "aws_cloudfront_distribution" "console" {
  enabled             = true
  comment             = "AI-DLC console (${var.environment})"
  default_root_object = "index.html"
  http_version        = "http2and3"
  price_class         = "PriceClass_100"
  aliases             = var.hostname != null ? [var.hostname] : []
  web_acl_id          = var.web_acl_arn

  origin {
    origin_id                = "console"
    domain_name              = aws_s3_bucket.this["ui"].bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.console.id
  }

  origin {
    origin_id   = "platform-api"
    domain_name = local.api_origin_hostname

    custom_origin_config {
      http_port                = 80
      https_port               = 443
      origin_protocol_policy   = "https-only"
      origin_ssl_protocols     = ["TLSv1.2"]
      origin_read_timeout      = 30
      origin_keepalive_timeout = 5
    }
  }

  default_cache_behavior {
    target_origin_id           = "console"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = true
    cache_policy_id            = local.cache_optimized
    response_headers_policy_id = aws_cloudfront_response_headers_policy.console.id

    function_association {
      event_type   = "viewer-request"
      function_arn = aws_cloudfront_function.console_routes.arn
    }
  }

  # Never cached; the Authorization header is forwarded, the Host header is not.
  dynamic "ordered_cache_behavior" {
    for_each = toset(["/invocations", "/ping"])

    content {
      path_pattern               = ordered_cache_behavior.value
      target_origin_id           = "platform-api"
      viewer_protocol_policy     = "https-only"
      allowed_methods            = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
      cached_methods             = ["GET", "HEAD"]
      cache_policy_id            = local.cache_disabled
      origin_request_policy_id   = local.all_viewer_no_host
      response_headers_policy_id = aws_cloudfront_response_headers_policy.console.id
    }
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = var.hostname == null
    acm_certificate_arn            = var.hostname != null ? var.acm_certificate_arn : null
    ssl_support_method             = var.hostname != null ? "sni-only" : null
    minimum_protocol_version       = var.hostname != null ? "TLSv1.2_2021" : null
  }

  lifecycle {
    precondition {
      condition     = var.hostname == null || var.acm_certificate_arn != null
      error_message = "acm_certificate_arn (us-east-1) is required when hostname is set."
    }
  }
}

data "aws_iam_policy_document" "console_bucket" {
  statement {
    sid       = "CloudFrontRead"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.this["ui"].arn}/*"]

    principals {
      type        = "Service"
      identifiers = ["cloudfront.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "AWS:SourceArn"
      values   = [aws_cloudfront_distribution.console.arn]
    }
  }

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.this["ui"].arn, "${aws_s3_bucket.this["ui"].arn}/*"]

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

resource "aws_s3_bucket_policy" "console" {
  bucket     = aws_s3_bucket.this["ui"].id
  policy     = data.aws_iam_policy_document.console_bucket.json
  depends_on = [aws_s3_bucket_public_access_block.this]
}
