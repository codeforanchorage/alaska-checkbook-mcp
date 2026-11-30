###############################################################################
# CloudWatch alarms for the MCP server.
#
# Surfaces Lambda errors/throttles, API Gateway 5XX spikes, and Lambda
# duration approaching the configured timeout. (The per-repo 4XX probing
# alarm was retired; the fleet POST /mcp alarm in mcp-stats covers it.)
#
# The alarms exist only when a topic is set, by name (`alarm_sns_topic_name`,
# a topic in this account and region) or by full ARN (`alarm_sns_topic_arn`,
# which wins when both are given). An alarm with no action notifies nobody
# and still costs $0.10 a month; the mcp-stats fleet probe and POST /mcp 4xx
# alarms cover every server either way.
###############################################################################

# The account the deploy runs in, so a tfvars file can name a topic without
# carrying the account ID.
data "aws_caller_identity" "current" {}

locals {
  alarm_topic_arn = (
    var.alarm_sns_topic_arn != "" ? var.alarm_sns_topic_arn :
    var.alarm_sns_topic_name != "" ? "arn:aws:sns:${var.aws_region}:${data.aws_caller_identity.current.account_id}:${var.alarm_sns_topic_name}" :
    ""
  )
  alarms_enabled = var.alarm_sns_topic_arn != "" || var.alarm_sns_topic_name != ""
  alarm_actions  = local.alarms_enabled ? [local.alarm_topic_arn] : []
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  count = local.alarms_enabled ? 1 : 0

  alarm_name          = "${local.lambda_name}-lambda-errors"
  alarm_description   = "Lambda function is returning errors"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.mcp_server.function_name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions
}

resource "aws_cloudwatch_metric_alarm" "lambda_throttles" {
  count = local.alarms_enabled ? 1 : 0

  alarm_name          = "${local.lambda_name}-lambda-throttles"
  alarm_description   = "Lambda function is being throttled (concurrency limit hit)"
  namespace           = "AWS/Lambda"
  metric_name         = "Throttles"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.mcp_server.function_name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions
}

resource "aws_cloudwatch_metric_alarm" "lambda_duration_near_timeout" {
  count = local.alarms_enabled ? 1 : 0

  alarm_name         = "${local.lambda_name}-lambda-duration-near-timeout"
  alarm_description  = "Lambda p95 duration is approaching the upstream time budget"
  namespace          = "AWS/Lambda"
  metric_name        = "Duration"
  extended_statistic = "p95"
  period             = 300
  evaluation_periods = 2
  # 90% of the plugin's query budget (`timeout` in config.yaml: 9s of 10s).
  # A local query is cut off at that budget and returns a readable error, so
  # durations stop at about 10s: a threshold tied to the Lambda timeout (28s)
  # sits in a range a slow query never reaches, and could only fire once
  # calls were being killed. This one fires when most calls are running into
  # the budget. data_status's portal check (live_check_timeout, at most 5s
  # more, usually a quarter of a second) is not included: it runs at most
  # once per six hours per warm container, too rarely to move a p95.
  threshold           = local.plugin_timeout * 1000 * 0.9
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.mcp_server.function_name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions
}

resource "aws_cloudwatch_metric_alarm" "apigw_5xx" {
  count = local.alarms_enabled ? 1 : 0

  alarm_name          = "${local.lambda_name}-apigw-5xx"
  alarm_description   = "API Gateway is returning 5XX responses"
  namespace           = "AWS/ApiGateway"
  metric_name         = "5XXError"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    ApiName = aws_api_gateway_rest_api.mcp_api.name
    Stage   = aws_api_gateway_stage.prod.stage_name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions
}
