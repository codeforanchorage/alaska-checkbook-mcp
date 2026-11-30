# Deployment Guide

How this server is deployed to AWS Lambda behind API Gateway. See
[Getting Started](GETTING_STARTED.md) for the short path and
[Security](SECURITY.md) for the model the settings below implement.

## Prerequisites

- AWS account and the AWS CLI, configured (`aws configure`)
- Terraform >= 1.0
- Python 3.11+ (the Lambda runtime is 3.14, which is what CI tests)
- `uv` on PATH or installed as `python -m uv`, so the package is built
  from `uv.lock`. Without it the script falls back to `requirements.txt`
  with a warning and marks the build unlocked.

## Deploying

`bash scripts/deploy.sh` is the only supported path. It validates the config,
builds the package from `uv.lock`, selects the Terraform workspace and
tfvars file for the environment, shows the plan, and applies only after
you confirm (`--yes` skips the prompt).

```bash
Copy-Item config-alaska-checkbook.yaml config.yaml   # once; the two must stay identical
bash scripts/deploy.sh --environment staging
python scripts/smoke_prod.py <staging-url>

bash scripts/deploy.sh --environment prod
python scripts/smoke_prod.py                     # no argument = prod
```

`--environment` is required. Three rules the script enforces:

- **`config.yaml` must equal `config-alaska-checkbook.yaml`.** The
  shipped file is gitignored, so the script compares the two and stops if
  they differ.
- **The working tree must be a commit.** Commit first, then deploy;
  `--allow-dirty` is for emergencies.
- **Dependencies come from `uv.lock`.** To move one: `uv lock --upgrade`,
  run the tests, commit the lock, deploy.

Every package carries `BUILD_INFO.json` (`commit`, `dirty`, `locked`). To
see what an environment runs, read that file out of the deployed zip
(`aws lambda get-function --query Code.Location`).

### Do not run Terraform by hand

A bare `terraform plan` inside `terraform/aws/` selects no workspace and
no tfvars file, so `lambda_name` falls back to its default and the plan
proposes to rename or recreate every resource. It also reads the stale
`terraform/aws/config.yaml`, which is a build artifact that `deploy.sh`
overwrites. Go through the script, including for a plan you only want to
read.

## Deploying your own copy

The Terraform here is wired to the Code for Anchorage AWS account. A fork
deploying elsewhere has to replace four things before the first deploy:

| What | Where | Why it will not work as shipped |
|---|---|---|
| State backend | `terraform/aws/backend.tf` | Points at this deployment's own private S3 bucket. Create your own bucket (see [terraform/bootstrap](../terraform/bootstrap/README.md)) and write your own `backend.tf`. |
| WAF | `use_shared_waf` in both tfvars files | `true` reads a web ACL ARN from an SSM parameter that another repository creates. Set it to `false` to get a dedicated ACL. |
| Access logging | `terraform/aws/api_gateway.tf` | Stage access logs need the account-level API Gateway CloudWatch role, which is created outside this repo. |
| Names and addresses | `terraform/aws/*.tfvars` | `lambda_name`, `custom_domain` and `alarm_sns_topic_name` are this deployment's own. |

Running the server locally needs none of this: see
[Getting Started](GETTING_STARTED.md).

## Endpoint

One public route, `POST /mcp`, on API Gateway. There is no Lambda
Function URL and no API key on this route.

```bash
cd terraform/aws
terraform workspace select alaska-checkbook-staging   # or -prod
terraform output -raw api_gateway_url                    # includes /mcp
```

Limits, per environment (`terraform/aws/<env>.tfvars`):

| Setting | Staging | Prod |
|---|---|---|
| API Gateway throttle (sustained / burst, req/s) | 5 / 10 | 15 / 30 |
| Lambda reserved concurrency | 5 | 30 |
| WAF per-IP limit (requests per 5 minutes) | 300 | 300, set on the shared ACL |

A throttled request gets HTTP 429. `api_quota_limit` is a daily quota for
the optional API-key route (`enable_gcc_route`, off here); it does not
apply to the public route.

## Configuration

`config.yaml` ships **inside** the Lambda package and is read at runtime;
it is not passed through the `OPENCONTEXT_CONFIG` environment variable,
which AWS caps at 4 KB. To change it: edit
`config-alaska-checkbook.yaml`, copy it to `config.yaml`, commit, and
deploy.

Two sizing values are read from `config.yaml` in preference to the tfvars,
and because one config file feeds both environments they apply to staging
and prod alike:

```yaml
aws:
  lambda_memory: 512
  lambda_timeout: 28
```

`lambda_timeout` cannot usefully be raised. Each layer of the ladder must
sit under the one above it:

| Layer | Value | Why |
|---|---|---|
| API Gateway integration | 29s | hard REST limit, not adjustable |
| Lambda (`lambda_timeout`) | 28s | self-terminates before the gateway gives up |
| Plugin (`timeout` + `live_check_timeout`) | 10s + 10s | a whole tool call's local queries share one budget; `data_status` adds two parallel metadata requests to the portal |

`aws.lambda_name` in `config.yaml` does **not** choose the function or the
environment; the tfvars file selected by `--environment` does.

## Monitoring

- **Lambda logs:** `/aws/lambda/<function-name>`, 14-day retention.
  `aws logs tail /aws/lambda/alaska-checkbook-mcp-prod --follow`
- **API Gateway access logs:** 30-day retention.
- **CloudWatch alarms** are created only when `alarm_sns_topic_name` (or
  `alarm_sns_topic_arn`) is set, which it is for prod and not for staging.

## Troubleshooting

| Issue | What to check |
|---|---|
| "Multiple Plugins Enabled" | Enable exactly one plugin in `config.yaml`. |
| Script stops on the config comparison | `Copy-Item config-alaska-checkbook.yaml config.yaml` |
| Script refuses a dirty tree | Commit, then deploy. |
| Script stops with "snapshot not found" | `python scripts/build_snapshot.py`, then deploy. The snapshot is gitignored and is packaged from `data/`. |
| Every tool call fails right after a deploy | The plugin refuses to start without its snapshot. Check that `data/alaska_checkbook.sqlite` is in the deployed zip. |
| `data_status` says the snapshot is behind the portal | The State has published a new month. Rebuild the snapshot, update the dated facts in the config's `instructions`, and redeploy. |
| `data_status` says the live check is unavailable | The State's portal did not answer within 10s (`live_check_timeout`). Every other tool is unaffected: they read the snapshot. |
| HTTP 500 | CloudWatch logs for the function. |
| HTTP 403 from a browser client | The `Origin` is not on the allowlist. See [Security](SECURITY.md). |

## Removing a deployment

There is no destroy command in the script, on purpose. Select the
workspace and pass the same tfvars file the deploy used, and read the plan
before confirming:

```bash
cd terraform/aws
terraform workspace select alaska-checkbook-staging
terraform destroy -var-file=staging.tfvars
```
