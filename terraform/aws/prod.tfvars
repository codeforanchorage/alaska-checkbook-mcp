lambda_name = "alaska-checkbook-mcp-prod"
stage_name  = "prod"
aws_region  = "us-west-2"
config_file = "config.yaml"
# 512 MB / 28 s: every tool is a few SQLite queries against the snapshot
# file packaged with the function. SQLite reads it a page at a time, so the
# file size (about 40 MB per four months of data) does not set the memory.
lambda_memory = 512
# Kept in sync with config.yaml, which WINS for this variable and for
# lambda_memory (main.tf reads `local.config.aws.*` first and only falls back
# to these vars). lambda_name uses the OPPOSITE precedence -- this file wins
# there -- so check main.tf per variable rather than assuming. 28s sits just
# under API Gateway's hard, non-adjustable 29s integration timeout so the
# Lambda self-terminates before the gateway gives up.
lambda_timeout = 28

# The alarms in cloudwatch_alarms.tf exist only when a topic is named. The
# name is resolved against the deploying account and region. Staging sets
# none and so has no alarms. This is the topic the Anchorage checkbook server
# already publishes to (it exists in the account); name a different one here
# if this server should alert somewhere else.
alarm_sns_topic_name = "anchorage-gis-mcp-prod-alarms"

api_quota_limit = 3000
# These two feed BOTH the usage plan and the stage-wide method settings
# (api_gateway.tf), so they are the effective throttle on the public /mcp
# route. Claude.ai connector requests share Anthropic's egress IPs, so many
# users count against one limit.
api_rate_limit  = 15
api_burst_limit = 30

# Two CNAMEs are required at the DNS host: the ACM validation record
# (from `terraform output acm_validation_cname_*`) and the traffic record
# pointing at `terraform output custom_domain_target`.
custom_domain = "alaska-checkbook.codeforanchorage.org"

# Cap concurrent Lambda executions. Cost and blast-radius protection if the
# WAF is bypassed.
lambda_reserved_concurrency = 30

# WAF per-IP rate limit (rolling 5-minute window). INFORMATIONAL while
# use_shared_waf = true: the live limit is the shared ACL's. Claude.ai
# connector traffic arrives from Anthropic's egress IPs, so many users share
# one per-IP counter. Kept equal so a rollback to a dedicated ACL restores
# the same limit.
waf_rate_limit_per_5min = 2000

# Public /mcp only; no API-key route.
enable_gcc_route = false

# Use the shared WAF instead of a dedicated ACL. A dedicated ACL costs
# ~$8/mo in fixed AWS charges regardless of traffic; the shared ACL keeps
# this server's limit as its own counter. The effective limit is set where
# the shared ACL is defined, not here. The rate-limit value above is
# retained so that rolling back (use_shared_waf = false) restores it.
use_shared_waf = true
