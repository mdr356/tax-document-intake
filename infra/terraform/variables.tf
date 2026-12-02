variable "region" {
  description = "AWS region. Must be one where Textract Analyze Lending is available."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Prefix for every resource this module creates."
  type        = string
  default     = "taxdoc-trial"
}

variable "closes_at" {
  description = "ISO date-time after which the trial refuses new sessions, e.g. 2026-12-11T23:59:00+00:00. Empty for no closing date."
  type        = string
  default     = ""
}

variable "access_code" {
  description = "The code visitors type to use the trial. Empty generates a random one. Keep it in terraform.tfvars, which is gitignored."
  type        = string
  default     = ""
  sensitive   = true
}

variable "ai_model" {
  description = "Amazon Bedrock model id for the two Claude steps (email draft, triage). The default is the cheapest current model. Empty turns both steps off. The account needs Bedrock access to this model."
  type        = string
  default     = "anthropic.claude-haiku-5-5"
}

variable "monthly_budget_usd" {
  description = "Monthly cost budget for the account, in USD. Alerts go to budget_email. 0 creates no budget."
  type        = number
  default     = 0
}

variable "budget_email" {
  description = "Where budget alerts are sent."
  type        = string
  default     = ""
}
