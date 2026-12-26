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

output "site_bucket_name" {
  description = "Bucket for the public standings page. Put this in .env as SITE_BUCKET."
  value       = google_storage_bucket.site.name
}

output "site_url" {
  description = "Public address of the standings page."
  value       = "https://storage.googleapis.com/${google_storage_bucket.site.name}/index.html"
}
