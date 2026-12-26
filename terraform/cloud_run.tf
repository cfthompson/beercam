# ---- Worker identity (least privilege) ---------------------------------------

resource "google_service_account" "worker" {
  account_id   = "beercam-worker"
  display_name = "BEERCAM worker"

  depends_on = [google_project_service.apis]
}

# Read clips from this bucket only, not every bucket in the project.
resource "google_storage_bucket_iam_member" "worker_clips_viewer" {
  bucket = google_storage_bucket.clips.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_project_iam_member" "worker_vertex" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_project_iam_member" "worker_firestore" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${google_service_account.worker.email}"
}

# ---- Cloud Run service (scales to zero) --------------------------------------

resource "google_cloud_run_v2_service" "worker" {
  name     = "beercam-worker"
  location = var.region

  # Eventarc calls the service with an identity token. No public access.
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = false

  template {
    service_account = google_service_account.worker.email
    timeout         = "300s"

    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }

    containers {
      image = var.container_image

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }

      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "true"
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.vertex_location
      }
      env {
        name  = "GEMINI_MODEL"
        value = var.gemini_model
      }
      env {
        name  = "FINISH_LINE_DESCRIPTION"
        value = var.finish_line_description
      }
      env {
        name  = "CLIPS_BUCKET"
        value = google_storage_bucket.clips.name
      }
    }
  }

  # Images are deployed outside Terraform (gcloud run deploy / CI). Don't revert them.
  lifecycle {
    ignore_changes = [
      template[0].containers[0].image,
      client,
      client_version,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.worker_vertex,
    google_project_iam_member.worker_firestore,
  ]
}

# ---- Eventarc trigger: new object finalized in the clips bucket ---------------

resource "google_service_account" "trigger" {
  account_id   = "beercam-trigger"
  display_name = "BEERCAM Eventarc trigger"

  depends_on = [google_project_service.apis]
}

resource "google_project_iam_member" "trigger_event_receiver" {
  project = var.project_id
  role    = "roles/eventarc.eventReceiver"
  member  = "serviceAccount:${google_service_account.trigger.email}"
}

resource "google_cloud_run_v2_service_iam_member" "trigger_invoker" {
  project  = var.project_id
  location = google_cloud_run_v2_service.worker.location
  name     = google_cloud_run_v2_service.worker.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.trigger.email}"
}

# Cloud Storage publishes direct events through Pub/Sub using its own service agent.
data "google_storage_project_service_account" "gcs" {
  depends_on = [google_project_service.apis]
}

resource "google_project_iam_member" "gcs_pubsub_publisher" {
  project = var.project_id
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${data.google_storage_project_service_account.gcs.email_address}"
}

resource "google_eventarc_trigger" "clip_finalized" {
  name     = "beercam-clip-finalized"
  location = var.region # must match the bucket location

  matching_criteria {
    attribute = "type"
    value     = "google.cloud.storage.object.v1.finalized"
  }
  matching_criteria {
    attribute = "bucket"
    value     = google_storage_bucket.clips.name
  }

  destination {
    cloud_run_service {
      service = google_cloud_run_v2_service.worker.name
      region  = var.region
      path    = "/"
    }
  }

  service_account = google_service_account.trigger.email

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.trigger_event_receiver,
    google_project_iam_member.gcs_pubsub_publisher,
    google_cloud_run_v2_service_iam_member.trigger_invoker,
  ]
}
