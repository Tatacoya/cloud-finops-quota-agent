variable "project_id" {
  description = "Google Cloud project ID where FinOps & Quota Guardian infrastructure is provisioned."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid 6-30 character lowercase GCP project ID."
  }
}

variable "region" {
  description = "Primary GCP region for regional resources (Cloud Run, Cloud SQL, Artifact Registry, GCS)."
  type        = string
  default     = "us-central1"
}

variable "vertex_ai_location" {
  description = "Vertex AI model inference location (Gemini 3 models require 'global')."
  type        = string
  default     = "global"
}

variable "environment" {
  description = "Deployment environment tier."
  type        = string
  default     = "staging"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of: dev, staging, prod."
  }
}

variable "service_name" {
  description = "Base name for provisioned agent resources."
  type        = string
  default     = "finops-quota-guardian"
}

variable "fast_model" {
  description = "Public Vertex AI Flash model ID for routing, telemetry collection, and compaction."
  type        = string
  default     = "gemini-3.8-flash"
}

variable "reasoning_model" {
  description = "Public Vertex AI Pro model ID for strategy, self-evaluation, and HITL execution."
  type        = string
  default     = "gemini-3.1-pro-preview"
}

variable "enable_cloud_sql" {
  description = "Provision a Cloud SQL PostgreSQL 16 instance for persistent ADK DatabaseSessionService."
  type        = bool
  default     = false
}

variable "cloud_sql_tier" {
  description = "Machine tier for the optional Cloud SQL PostgreSQL instance."
  type        = string
  default     = "db-f1-micro"
}

variable "private_network_self_link" {
  description = "VPC network self-link (with Private Services Access) required when enable_cloud_sql is true."
  type        = string
  default     = null
}

variable "enable_cloud_run" {
  description = "Provision an optional authenticated Cloud Run v2 service (alternative to Agent Runtime)."
  type        = bool
  default     = false
}

variable "container_image" {
  description = "Container image URI used when enable_cloud_run is true."
  type        = string
  default     = "us-docker.pkg.dev/cloudrun/container/hello"
}

variable "github_repository" {
  description = "Optional 'owner/repo' string to enable keyless GitHub Actions Workload Identity Federation."
  type        = string
  default     = ""
}

variable "labels" {
  description = "Common resource labels for FinOps cost attribution."
  type        = map(string)

  default = {
    app        = "finops-quota-guardian"
    managed_by = "terraform"
    data_class = "synthetic"
  }
}
