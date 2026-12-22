output "runtime_service_account_email" {
  description = "Email of the dedicated least-privilege runtime service account."
  value       = google_service_account.agent_runtime.email
}

output "staging_bucket_name" {
  description = "Private GCS staging bucket for Agent Runtime packaging."
  value       = google_storage_bucket.agent_staging.name
}

output "artifact_registry_repository" {
  description = "Artifact Registry Docker repository ID."
  value       = google_artifact_registry_repository.agent_images.id
}

output "secret_ids" {
  description = "Secret Manager secret IDs (populate versions out-of-band)."
  value       = sort(keys(google_secret_manager_secret.agent_secrets))
}

output "cloud_run_uri" {
  description = "Optional Cloud Run v2 service URI (null when enable_cloud_run is false)."
  value       = var.enable_cloud_run ? google_cloud_run_v2_service.agent[0].uri : null
}

output "workload_identity_provider" {
  description = "Optional WIF provider resource name for keyless GitHub Actions."
  value       = var.github_repository != "" ? google_iam_workload_identity_pool_provider.github[0].name : null
}
