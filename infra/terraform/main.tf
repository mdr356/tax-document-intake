# The hosted trial: a static page (S3 behind CloudFront), an API (one Lambda with a
# function URL), and one private bucket for uploads, status and Textract staging.
# Everything is created by this module and removed by `terraform destroy`.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws     = { source = "hashicorp/aws", version = ">= 5.60" }
    random  = { source = "hashicorp/random", version = ">= 3.6" }
    archive = { source = "hashicorp/archive", version = ">= 2.4" }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = var.name }
  }
}

data "aws_caller_identity" "me" {}

resource "random_id" "suffix" {
  byte_length = 4
}

resource "random_password" "access_code" {
  length  = 14
  special = false
}

locals {
  root        = "${path.module}/../.."
  web         = "${local.root}/web"
  function    = "${var.name}-api-${random_id.suffix.hex}"
  access_code = var.access_code != "" ? var.access_code : random_password.access_code.result
  code_param  = "/${var.name}/${random_id.suffix.hex}/access-code"
  site_origin = "https://${aws_cloudfront_distribution.site.domain_name}"
  mime = {
    html = "text/html; charset=utf-8"
    js   = "application/javascript"
    json = "application/json"
    pdf  = "application/pdf"
    css  = "text/css"
  }
}

# --- Uploads, status and Textract staging -------------------------------------------------

resource "aws_s3_bucket" "trial" {
  bucket        = "${var.name}-data-${random_id.suffix.hex}"
  force_destroy = true # destroy removes any files still inside
}

resource "aws_s3_bucket_public_access_block" "trial" {
  bucket                  = aws_s3_bucket.trial.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "trial" {
  bucket = aws_s3_bucket.trial.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Everything a visitor uploads is gone within a day, whether or not anyone deletes it.
resource "aws_s3_bucket_lifecycle_configuration" "trial" {
  bucket = aws_s3_bucket.trial.id
  rule {
    id     = "expire-uploads"
    status = "Enabled"
    filter {}
    expiration {
      days = 1
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# The browser posts files straight to this bucket with a short-lived signed form.
resource "aws_s3_bucket_cors_configuration" "trial" {
  bucket = aws_s3_bucket.trial.id
  cors_rule {
    allowed_methods = ["POST"]
    allowed_origins = [local.site_origin]
    allowed_headers = ["*"]
    max_age_seconds = 300
  }
}

# --- The access code ----------------------------------------------------------------------

resource "aws_ssm_parameter" "access_code" {
  name  = local.code_param
  type  = "SecureString"
  value = local.access_code
}

# --- The API ------------------------------------------------------------------------------

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "api" {
  statement {
    sid       = "Files"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.trial.arn}/*"]
  }
  statement {
    sid       = "ListFiles"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.trial.arn]
  }
  statement {
    sid       = "ReadDocuments"
    actions   = ["textract:StartLendingAnalysis", "textract:GetLendingAnalysis"]
    resources = ["*"] # Textract has no resource-level permissions for these actions
  }
  statement {
    sid       = "StartOwnRun"
    actions   = ["lambda:InvokeFunction"]
    resources = ["arn:aws:lambda:${var.region}:${data.aws_caller_identity.me.account_id}:function:${local.function}"]
  }
  statement {
    sid       = "ReadAccessCode"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.access_code.arn]
  }
  statement {
    sid       = "AskClaude"
    actions   = ["bedrock-mantle:CreateInference"]
    resources = ["*"] # narrow to the model's ARN once the first deploy shows its exact form
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.api.arn}:*"]
  }
}

resource "aws_iam_role" "api" {
  name               = "${local.function}-role"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy" "api" {
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/${local.function}"
  retention_in_days = 7
}

# `make build` produces this folder: the package plus its Linux dependencies.
data "archive_file" "api" {
  type        = "zip"
  source_dir  = "${local.root}/.build/lambda"
  output_path = "${local.root}/.build/lambda.zip"
}

resource "aws_lambda_function" "api" {
  function_name    = local.function
  role             = aws_iam_role.api.arn
  runtime          = "python3.12"
  architectures    = ["x86_64"]
  handler          = "taxdoc_intake.hosted.lambda_handler.handler"
  filename         = data.archive_file.api.output_path
  source_code_hash = data.archive_file.api.output_base64sha256
  timeout          = 600  # a run reads up to ten documents, one Textract job each
  memory_size      = 1024 # more memory also means more CPU, which shortens cold starts
  # At most this many copies run at once: a hard ceiling on what an open link can spend.
  reserved_concurrent_executions = 5

  environment {
    variables = {
      TRIAL_BUCKET        = aws_s3_bucket.trial.id
      ACCESS_CODE_PARAM   = aws_ssm_parameter.access_code.name
      ACCESS_CODE_VERSION = aws_ssm_parameter.access_code.version # a new code restarts the function
      TAXDOC_AI           = var.ai_model == "" ? "" : "bedrock"
      TAXDOC_AI_MODEL     = var.ai_model
      CLOSES_AT           = var.closes_at
    }
  }
  depends_on = [aws_cloudwatch_log_group.api, aws_iam_role_policy.api]
}

# A failed background run is not retried: the page shows the failure instead.
resource "aws_lambda_function_event_invoke_config" "api" {
  function_name          = aws_lambda_function.api.function_name
  maximum_retry_attempts = 0
}

resource "aws_lambda_function_url" "api" {
  function_name      = aws_lambda_function.api.function_name
  authorization_type = "NONE" # the access code is checked by the application
  cors {
    allow_origins = [local.site_origin]
    allow_methods = ["GET", "POST"]
    allow_headers = ["content-type"]
    max_age       = 300
  }
}

resource "aws_lambda_permission" "url" {
  statement_id           = "PublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.api.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

# --- The page -----------------------------------------------------------------------------

resource "aws_s3_bucket" "site" {
  bucket        = "${var.name}-site-${random_id.suffix.hex}"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "site" {
  bucket                  = aws_s3_bucket.site.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_object" "site" {
  for_each      = setsubtract(fileset(local.web, "**"), ["config.js"])
  bucket        = aws_s3_bucket.site.id
  key           = each.value
  source        = "${local.web}/${each.value}"
  etag          = filemd5("${local.web}/${each.value}")
  content_type  = lookup(local.mime, reverse(split(".", each.value))[0], "application/octet-stream")
  cache_control = "no-cache" # browsers must check for a newer page on every visit
}

# Tells the page where the API lives. Generated here, so the URL is never committed.
resource "aws_s3_object" "config" {
  bucket        = aws_s3_bucket.site.id
  key           = "config.js"
  content       = "window.TAXDOC_API = \"${trimsuffix(aws_lambda_function_url.api.function_url, "/")}\";\n"
  content_type  = "application/javascript"
  cache_control = "no-store"
}

resource "aws_cloudfront_origin_access_control" "site" {
  name                              = "${var.name}-site-${random_id.suffix.hex}"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

data "aws_cloudfront_response_headers_policy" "security" {
  name = "Managed-SecurityHeadersPolicy"
}

data "aws_cloudfront_cache_policy" "no_cache" {
  name = "Managed-CachingDisabled"
}

resource "aws_cloudfront_distribution" "site" {
  enabled             = true
  default_root_object = "index.html"
  price_class         = "PriceClass_100"
  comment             = "${var.name} trial page"

  origin {
    origin_id                = "site"
    domain_name              = aws_s3_bucket.site.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.site.id
  }

  default_cache_behavior {
    target_origin_id           = "site"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD"]
    cached_methods             = ["GET", "HEAD"]
    cache_policy_id            = data.aws_cloudfront_cache_policy.no_cache.id
    response_headers_policy_id = data.aws_cloudfront_response_headers_policy.security.id
    compress                   = true
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}

data "aws_iam_policy_document" "site" {
  statement {
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.site.arn}/*"]
    principals {
      type        = "Service"
      identifiers = ["cloudfront.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "AWS:SourceArn"
      values   = [aws_cloudfront_distribution.site.arn]
    }
  }
}

resource "aws_s3_bucket_policy" "site" {
  bucket = aws_s3_bucket.site.id
  policy = data.aws_iam_policy_document.site.json
}

# --- Cost alarm ---------------------------------------------------------------------------

resource "aws_budgets_budget" "trial" {
  count        = var.monthly_budget_usd > 0 && var.budget_email != "" ? 1 : 0
  name         = "${var.name}-${random_id.suffix.hex}"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }
}
