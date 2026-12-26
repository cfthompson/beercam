output "clips_bucket_name" {
  description = "Bucket that receives finish-line clips."
  value       = google_storage_bucket.clips.name
}

output "cloud_run_service_url" {
  description = "URL of the worker service (requires an identity token to call)."
  value       = google_cloud_run_v2_service.worker.uri
}

output "worker_service_account_email" {
  description = "Service account the worker runs as."
  value       = google_service_account.worker.email
}
