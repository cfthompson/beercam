terraform {
  required_version = ">= 1.5"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region

  # The Billing Budgets API rejects user (ADC) credentials unless the request is
  # billed to a project. Harmless when no budget is created.
  user_project_override = true
  billing_project       = var.project_id
}

data "google_project" "this" {
  project_id = var.project_id

  depends_on = [google_project_service.apis]
}

locals {
  required_apis = toset([
    "run.googleapis.com",              # Cloud Run
    "aiplatform.googleapis.com",       # Vertex AI / Gemini
    "storage.googleapis.com",          # Cloud Storage
    "firestore.googleapis.com",        # Firestore database
    "eventarc.googleapis.com",         # Eventarc triggers
    "cloudbuild.googleapis.com",       # Cloud Build, to containerize the worker
    "artifactregistry.googleapis.com", # Artifact Registry, to store the image
    # Dependencies of the resources above, not features in their own right:
    "pubsub.googleapis.com",               # Eventarc delivers Cloud Storage events through it
    "cloudresourcemanager.googleapis.com", # Terraform sets project-level IAM through it
    "iam.googleapis.com",                  # service accounts
  ])

  apis = var.billing_account_id == "" ? local.required_apis : setunion(local.required_apis, ["billingbudgets.googleapis.com"])
}

resource "google_project_service" "apis" {
  for_each = local.apis

  project = var.project_id
  service = each.value

  # Leave APIs enabled on destroy so other things in the project keep working.
  disable_on_destroy = false
}
