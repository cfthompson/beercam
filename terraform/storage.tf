resource "google_storage_bucket" "clips" {
  name     = "${var.project_id}-beercam-clips"
  location = var.region

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = var.bucket_force_destroy

  # Cost guardrail: clips are only needed long enough to score and audit a race.
  lifecycle_rule {
    condition {
      age = var.clip_retention_days
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.apis]
}
