# Terraform Configurations

## AWS (Primary)

Deploy OpenContext to AWS Lambda. See [Deployment Guide](../docs/DEPLOYMENT.md).

### First-time setup: Bootstrap backend (forks only)

The AWS configuration uses S3 for state storage. This deployment's bucket already exists. A fork deploying to its own account runs the bootstrap **once** to create one, then writes its own `aws/backend.tf`. See [bootstrap/README.md](bootstrap/README.md) for details:

```bash
cd bootstrap
terraform init
terraform apply
```

### Deploy OpenContext

Use the deploy script, from the project root. It is the only supported path:

```bash
./scripts/deploy.sh --environment staging
```

Do not run `terraform plan` or `apply` by hand in `aws/`. Without the workspace and the `<env>.tfvars` file the script selects, `lambda_name` falls back to its default and the plan proposes to rename or recreate every resource; it also reads `aws/config.yaml`, a build artifact the script overwrites. See the [Deployment Guide](../docs/DEPLOYMENT.md).

### State backend

State lives in the S3 bucket named in [aws/backend.tf](aws/backend.tf), which the other Anchorage MCP servers share, under the workspaces `anchorage-checkbook-staging` and `anchorage-checkbook-prod`. Do not replace that file. A fork deploying to its own AWS account should create a bucket and lock table and write its own `backend.tf` before the first `terraform init`.

## Other Clouds

- **GCP:** [gcp/](gcp/) – Coming soon
- **Azure:** [azure/](azure/) – Coming soon
