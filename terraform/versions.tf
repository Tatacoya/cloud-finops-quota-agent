terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 6.0.0, < 8.0.0"
    }
  }

  # Configure remote state per environment via:
  #   terraform init -backend-config="bucket=<YOUR_TF_STATE_BUCKET>" -backend-config="prefix=finops-agent/staging"
  # backend "gcs" {}
}

provider "google" {
  project = var.project_id
  region  = var.region
}
