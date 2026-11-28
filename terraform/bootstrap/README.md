# Terraform Backend Bootstrap

Creates an S3 bucket and DynamoDB table for Terraform remote state.

**For forks deploying to their own AWS account.** The Code for Anchorage deployment does not use this: its state lives in the bucket named in [`../aws/backend.tf`](../aws/backend.tf). The defaults below (bucket name, `us-east-1`) are not that bucket's; set the variables to your own values and point your own `backend.tf` at the result.

## Prerequisites

- AWS CLI configured
- Terraform >= 1.0

## Usage

Run this **once** before using the main `terraform/aws` configuration:

```bash
cd terraform/bootstrap
terraform init
terraform apply
```

This creates:

- **S3 bucket** `opencontext-terraform-state` – stores Terraform state with versioning and encryption
- **DynamoDB table** `terraform-state-lock` – available for state locking (optional)

**Note:** The bucket name and region must match the backend block in `terraform/aws/backend.tf`.

## Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `aws_region` | `us-east-1` | AWS region for backend resources |
| `state_bucket_name` | `opencontext-terraform-state` | S3 bucket name (must match `terraform/aws/backend.tf`) |
| `lock_table_name` | `terraform-state-lock` | DynamoDB table name |

## After Bootstrap

Deploy with the script from the project root, never with a bare `terraform plan`:

```bash
./scripts/deploy.sh --environment staging
```
