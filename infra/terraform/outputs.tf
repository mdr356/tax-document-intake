output "trial_url" {
  description = "The private link to share."
  value       = "https://${aws_cloudfront_distribution.site.domain_name}/"
}

output "access_code" {
  description = "Show with: terraform output -raw access_code"
  value       = local.access_code
  sensitive   = true
}

output "data_bucket" {
  description = "Uploads, status and Textract staging. Emptied by `make purge`."
  value       = aws_s3_bucket.trial.id
}
