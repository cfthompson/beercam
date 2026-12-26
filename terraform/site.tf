# Public standings page: static HTML written by `python admin.py publish`.
# Kept in its own bucket so the clips bucket stays private.
resource "google_storage_bucket" "site" {
  name     = "${var.project_id}-beercam-site"
  location = var.region

  uniform_bucket_level_access = true
  public_access_prevention    = "inherited" # the clips bucket enforces it, this one must not
  force_destroy               = true        # the pages are regenerated from Firestore

  depends_on = [google_project_service.apis]
}

# Anyone can read a page if they know its URL, but cannot list the bucket.
resource "google_storage_bucket_iam_member" "site_public_read" {
  bucket = google_storage_bucket.site.name
  role   = "roles/storage.legacyObjectReader"
  member = "allUsers"
}
