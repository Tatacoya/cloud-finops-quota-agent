# Deployment Guide — Terraform & `agents-cli`

This guide deploys **FinOps & Quota Guardian** to Google Cloud using **Terraform**
for governed infrastructure and **`google-agents-cli` (`agents-cli`)** for
packaging and deploying the ADK agent to **Agent Runtime** (or optionally
**Cloud Run v2**).

## Prerequisites

- Python `>= 3.11` and [`uv`](https://docs.astral.sh/uv/)
- Google Cloud CLI (`gcloud`) authenticated with an isolated sandbox project
- Terraform `>= 1.6`
- `google-agents-cli` (`uv tool install google-agents-cli --upgrade`)

## 1. Authenticate & Select Your GCP Project

```bash
export PROJECT_ID="your-gcp-project-id"
gcloud auth login --update-adc
gcloud config set project "${PROJECT_ID}"
gcloud auth application-default set-quota-project "${PROJECT_ID}"
```

> **Gemini 3 endpoint note:** `gemini-3.8-flash` and `gemini-3.1-pro-preview`
> require `GOOGLE_CLOUD_LOCATION=global`. Keep regional resources (GCS staging,
> Cloud SQL, Cloud Run, Agent Runtime) in `FINOPS_RESOURCE_REGION=us-central1`.

## 2. Provision Infrastructure with Terraform

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars to set project_id (and optionally enable_cloud_sql / github_repository)

terraform init
terraform fmt -check -recursive
terraform validate
terraform plan -out=tfplan
terraform apply tfplan
cd ..
```

Terraform provisions:
- Required GCP APIs (Vertex AI, Secret Manager, Cloud Trace, Cloud Logging, Monitoring, etc.)
- Dedicated least-privilege runtime service account (`finops-agent-<env>-sa`) with **zero** static JSON keys
- Secret Manager containers (`finops-session-db-url`, `finops-alert-webhook-token`) with **secret-scoped** `roles/secretmanager.secretAccessor`
- Private Artifact Registry repo and uniform-access GCS staging bucket (30-day lifecycle, public access prevention enforced)
- Log-based metric tracking `event_type="guardrail_blocked"`
- Optional Cloud SQL PostgreSQL 16 (SSL-only, private IP) for `DatabaseSessionService`
- Optional authenticated Cloud Run v2 service (no `allUsers` binding, Secret Manager `secret_key_ref` injection)
- Optional Workload Identity Federation (WIF) pool/provider for keyless GitHub Actions CI/CD

## 3. Populate Secrets in Secret Manager (Out-of-Band)

```bash
# Session DB URL (replace with your Cloud SQL asyncpg URL in production)
read -rs SESSION_DB_URL
printf '%s' "${SESSION_DB_URL}" | gcloud secrets versions add finops-session-db-url --data-file=-
unset SESSION_DB_URL

# Optional outbound escalation webhook signing token
read -rs WEBHOOK_TOKEN
printf '%s' "${WEBHOOK_TOKEN}" | gcloud secrets versions add finops-alert-webhook-token --data-file=-
unset WEBHOOK_TOKEN
```

## 4. Test Locally with `agents-cli` / ADK Playground

```bash
# Install and initialize agents-cli
uv tool install google-agents-cli --upgrade
# Optional: register assistant skills (requires Node.js/npx)
# uvx google-agents-cli setup

# Run the local interactive playground
agents-cli playground
# Or directly with ADK:
uv run adk web .
```

## 5. Deploy to Agent Runtime with `agents-cli`

The repository includes `agents-cli-manifest.yaml` targeting `agent_runtime`:

```bash
export GOOGLE_GENAI_USE_VERTEXAI=True
export GOOGLE_CLOUD_PROJECT="${PROJECT_ID}"
export GOOGLE_CLOUD_LOCATION=global

agents-cli deploy
```

After deployment, `agents-cli` writes `deployment_metadata.json` (gitignored so
project-specific resource IDs are never committed). To switch sessions and
long-term memory to managed Vertex AI backends, set:

```bash
export FINOPS_SESSION_BACKEND=vertex
export FINOPS_MEMORY_BACKEND=vertex
export FINOPS_AGENT_ENGINE_ID="<AGENT_ENGINE_ID_FROM_DEPLOYMENT_METADATA>"
```

Optionally publish the deployed agent to Gemini Enterprise:

```bash
agents-cli publish gemini
```

## 6. Alternative: Deploy Container to Cloud Run v2

```bash
export REGION="us-central1"
export IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/finops-quota-guardian-staging/agent:0.1.0"

gcloud builds submit --tag "${IMAGE}" .
terraform -chdir=terraform apply \
  -var="project_id=${PROJECT_ID}" \
  -var="enable_cloud_run=true" \
  -var="container_image=${IMAGE}"
```

## 7. Verify & Roll Back

- **Offline quality gate:** `make lint && make test && make eval && make hygiene`
- **Live evaluation:** `uv run python eval/run_eval.py --mode live --num-runs 1`
- **Cloud Trace & Logging:** filter logs by `jsonPayload.service="cloud-finops-quota-agent"` and `jsonPayload.event_type="intent_outcome_summary"`.
- **Rollback / cleanup:** redeploy a prior Git tag with `agents-cli deploy`, or tear down a sandbox environment with `terraform -chdir=terraform destroy`.
