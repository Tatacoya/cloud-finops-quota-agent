locals {
  name_prefix = "${var.service_name}-${var.environment}"

  required_apis = toset([
    "aiplatform.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudtrace.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "sqladmin.googleapis.com",
    "storage.googleapis.com",
  ])

  runtime_roles = toset([
    "roles/aiplatform.user",
    "roles/cloudtrace.agent",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ])

  secret_ids = toset([
    "finops-session-db-url",
    "finops-alert-webhook-token",
  ])

  common_labels = merge(var.labels, {
    environment = var.environment
  })
}

# -----------------------------------------------------------------------------
# 1. Required Google Cloud APIs
# -----------------------------------------------------------------------------
resource "google_project_service" "apis" {
  for_each = local.required_apis

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# -----------------------------------------------------------------------------
# 2. Dedicated Least-Privilege Runtime Service Account (no static JSON keys)
# -----------------------------------------------------------------------------
resource "google_service_account" "agent_runtime" {
  project      = var.project_id
  account_id   = "finops-agent-${var.environment}-sa"
  display_name = "FinOps & Quota Guardian Runtime (${var.environment})"
  description  = "Least-privilege identity for FinOps & Quota Guardian on Agent Runtime / Cloud Run."

  depends_on = [google_project_service.apis]
}

resource "google_project_iam_member" "agent_runtime_roles" {
  for_each = local.runtime_roles

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.agent_runtime.email}"
}

resource "google_project_iam_member" "agent_cloudsql_client" {
  count = var.enable_cloud_sql ? 1 : 0

  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.agent_runtime.email}"
}

# -----------------------------------------------------------------------------
# 3. Secret Manager Containers (values are populated out-of-band, never in IaC)
# -----------------------------------------------------------------------------
resource "google_secret_manager_secret" "agent_secrets" {
  for_each = local.secret_ids

  project   = var.project_id
  secret_id = each.value
  labels    = local.common_labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# Secret-scoped accessor binding (intentionally NOT project-wide).
resource "google_secret_manager_secret_iam_member" "agent_secret_accessor" {
  for_each = google_secret_manager_secret.agent_secrets

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.agent_runtime.email}"
}

# -----------------------------------------------------------------------------
# 4. Artifact Registry & Staging GCS Bucket (private, uniform access)
# -----------------------------------------------------------------------------
resource "google_artifact_registry_repository" "agent_images" {
  project       = var.project_id
  location      = var.region
  repository_id = local.name_prefix
  description   = "Container images for FinOps & Quota Guardian (${var.environment})."
  format        = "DOCKER"
  labels        = local.common_labels

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket" "agent_staging" {
  project                     = var.project_id
  name                        = "${var.project_id}-finops-${var.environment}-stg"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = var.environment != "prod"
  labels                      = local.common_labels

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      age = 30
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "agent_staging_rw" {
  bucket = google_storage_bucket.agent_staging.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.agent_runtime.email}"
}

# -----------------------------------------------------------------------------
# 5. Optional Cloud SQL PostgreSQL 16 (persistent ADK DatabaseSessionService)
# -----------------------------------------------------------------------------
resource "google_sql_database_instance" "sessions" {
  count = var.enable_cloud_sql ? 1 : 0

  project             = var.project_id
  name                = "${local.name_prefix}-sessions"
  region              = var.region
  database_version    = "POSTGRES_16"
  deletion_protection = var.environment == "prod"

  settings {
    tier              = var.cloud_sql_tier
    availability_type = var.environment == "prod" ? "REGIONAL" : "ZONAL"
    user_labels       = local.common_labels

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = var.environment == "prod"
    }

    ip_configuration {
      ipv4_enabled    = false
      private_network = var.private_network_self_link
      ssl_mode        = "ENCRYPTED_ONLY"
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_sql_database" "adk_sessions" {
  count = var.enable_cloud_sql ? 1 : 0

  project  = var.project_id
  instance = google_sql_database_instance.sessions[0].name
  name     = "finops_adk_sessions"
}

# -----------------------------------------------------------------------------
# 6. Optional Cloud Run v2 Service (authenticated, Secret Manager env injection)
# -----------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "agent" {
  count = var.enable_cloud_run ? 1 : 0

  project             = var.project_id
  name                = local.name_prefix
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
  deletion_protection = var.environment == "prod"
  labels              = local.common_labels

  template {
    service_account = google_service_account.agent_runtime.email

    scaling {
      min_instance_count = 0
      max_instance_count = 5
    }

    containers {
      image = var.container_image

      env {
        name  = "FINOPS_ENV"
        value = var.environment
      }
      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "True"
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.vertex_ai_location
      }
      env {
        name  = "FINOPS_RESOURCE_REGION"
        value = var.region
      }
      env {
        name  = "FINOPS_FAST_MODEL"
        value = var.fast_model
      }
      env {
        name  = "FINOPS_REASONING_MODEL"
        value = var.reasoning_model
      }
      env {
        name  = "FINOPS_TRACE_EXPORTER"
        value = "cloud_trace"
      }
      env {
        name  = "FINOPS_SECRET_BACKEND"
        value = "auto"
      }
      env {
        name = "FINOPS_SESSION_DB_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.agent_secrets["finops-session-db-url"].secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "FINOPS_ALERT_WEBHOOK_TOKEN"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.agent_secrets["finops-alert-webhook-token"].secret_id
            version = "latest"
          }
        }
      }
    }
  }

  depends_on = [
    google_secret_manager_secret_iam_member.agent_secret_accessor,
    google_project_iam_member.agent_runtime_roles,
  ]
}

# -----------------------------------------------------------------------------
# 7. Log-Based Metric & Alert for Guardrail Blocks (Observability)
# -----------------------------------------------------------------------------
resource "google_logging_metric" "guardrail_blocks" {
  project     = var.project_id
  name        = "${local.name_prefix}-guardrail-blocks"
  description = "Count of requests or tool calls halted by FinOps & Quota Guardian guardrails."
  filter      = "jsonPayload.service=\"cloud-finops-quota-agent\" AND jsonPayload.event_type=\"guardrail_blocked\""

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }

  depends_on = [google_project_service.apis]
}

# -----------------------------------------------------------------------------
# 8. Optional Keyless GitHub Actions CI/CD (Workload Identity Federation)
# -----------------------------------------------------------------------------
resource "google_iam_workload_identity_pool" "github" {
  count = var.github_repository != "" ? 1 : 0

  project                   = var.project_id
  workload_identity_pool_id = "github-finops-${var.environment}"
  display_name              = "GitHub Actions (${var.environment})"
  description               = "Keyless OIDC federation for FinOps & Quota Guardian CI/CD."

  depends_on = [google_project_service.apis]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  count = var.github_repository != "" ? 1 : 0

  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github[0].workload_identity_pool_id
  workload_identity_pool_provider_id = "github-oidc"
  display_name                       = "GitHub OIDC Provider"
  attribute_condition                = "assertion.repository == '${var.github_repository}'"

  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.actor"      = "assertion.actor"
    "attribute.repository" = "assertion.repository"
  }

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "github_wif_user" {
  count = var.github_repository != "" ? 1 : 0

  service_account_id = google_service_account.agent_runtime.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github[0].name}/attribute.repository/${var.github_repository}"
}
