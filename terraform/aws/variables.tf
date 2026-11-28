variable "lambda_name" {
  description = "Name of the Lambda function"
  type        = string
  default     = "opencontext-mcp-server"
}

variable "aws_region" {
  description = "AWS region for deployment"
  type        = string
  default     = "us-west-2"
}

variable "config_file" {
  description = "Path to config.yaml file"
  type        = string
  default     = "../../config.yaml"
}

variable "lambda_memory" {
  description = "Lambda memory in MB"
  type        = number
  default     = 512
}

variable "lambda_timeout" {
  description = "Lambda timeout in seconds. Must stay under the 29s API Gateway integration timeout. config.yaml aws.lambda_timeout takes precedence."
  type        = number
  default     = 28
}

variable "lambda_reserved_concurrency" {
  description = "Reserved concurrent executions cap for the Lambda. -1 means unreserved (default account limit). Set to a small integer (e.g. 10) to bound cost and blast radius from traffic spikes."
  type        = number
  default     = 10
}

variable "api_quota_limit" {
  description = "Daily request quota on the usage plan. Usage plans only meter requests that carry an API key, so this does not limit the public /mcp route."
  type        = number
  default     = 1000
}

variable "api_rate_limit" {
  description = "API Gateway requests per second rate limit"
  type        = number
  default     = 5
}

variable "api_burst_limit" {
  description = "API Gateway burst limit"
  type        = number
  default     = 10
}

variable "stage_name" {
  description = "API Gateway stage name (e.g. prod, dev, staging)"
  type        = string
  default     = "staging"
}

variable "custom_domain" {
  description = "Custom domain name for API Gateway (leave empty to skip custom domain setup)"
  type        = string
  default     = ""
}

variable "waf_rate_limit_per_5min" {
  description = "WAF per-IP rate limit over a 5-minute window. Set to 0 to disable WAF entirely."
  type        = number
  default     = 1000
}

variable "alarm_sns_topic_name" {
  description = "Optional name of an SNS topic, in the deploying account and region, to notify on CloudWatch alarm state changes. With this and alarm_sns_topic_arn both empty, no alarms are created."
  type        = string
  default     = ""
}

variable "alarm_sns_topic_arn" {
  description = "Optional full SNS topic ARN, for a topic in another account or region. Overrides alarm_sns_topic_name."
  type        = string
  default     = ""
}

variable "enable_gcc_route" {
  description = "Create the hardened, API-key-required /mcp-gcc route (for the M365 GCC Copilot consumer) on the same Lambda. Leave false on deployments that only serve the public /mcp route."
  type        = bool
  default     = false
}

variable "use_shared_waf" {
  description = <<-EOT
    Associate this MCP's API Gateway stage with the FLEET-WIDE WAFv2 web ACL
    (created by the mcp-stats repo) instead of standing up a dedicated one here.

    The shared ACL must already exist and have published its ARN to SSM before
    this is turned on. Flipping this to true DESTROYS this repo's own web ACL,
    so the shared ACL must already carry an equivalent rule for this MCP.
  EOT
  type        = bool
  default     = false
}

variable "shared_waf_ssm_parameter" {
  description = <<-EOT
    SSM Parameter Store path holding the shared fleet web ACL's ARN. Must match
    `fleet_waf_ssm_parameter` in the mcp-stats repo.
  EOT
  type        = string
  default     = "/mcp-fleet/waf/web_acl_arn"
}
