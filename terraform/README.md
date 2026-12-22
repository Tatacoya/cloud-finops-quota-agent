# Terraform Infrastructure — FinOps & Quota Guardian

Provisions the supporting Google Cloud infrastructure with least-privilege IAM,
Secret Manager containers (no secret values stored in Terraform state or code),
private staging storage, log-based guardrail metrics, and optional Cloud SQL,
Cloud Run v2, and keyless GitHub Actions Workload Identity Federation (WIF).

## Usage

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars   # edit project_id (gitignored)
terraform init
terraform fmt -check -recursive
terraform validate
terraform plan -out=tfplan
terraform apply tfplan
```

## Populate Secret Manager Versions (Out-of-Band)

Secret payloads are intentionally excluded from `.tf` files and `.tfvars`:

```bash
printf '%s' 'sqlite+aiosqlite:///./data/runtime/finops_sessions.db' \
  | gcloud secrets versions add finops-session-db-url --data-file=-

# For PostgreSQL on Cloud SQL, pass your connection string via stdin (never commit it).
read -rs WEBHOOK_TOKEN
printf '%s' "${WEBHOOK_TOKEN}" \
  | gcloud secrets versions add finops-alert-webhook-token --data-file=-
unset WEBHOOK_TOKEN
```

> **Security note:** `google_cloud_run_v2_service.agent` uses
> `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER` and intentionally grants **no**
> `allUsers` or `allAuthenticatedUsers` invoker binding.
