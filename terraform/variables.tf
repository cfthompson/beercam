variable "project_id" {
  description = "GCP project ID to deploy into."
  type        = string
}

variable "region" {
  description = "Region for Cloud Run, the clips bucket, Eventarc and Firestore."
  type        = string
  default     = "us-east1"
}

variable "vertex_location" {
  description = "Vertex AI location the worker calls Gemini in. Kept separate because model availability varies by region."
  type        = string
  default     = "us-central1"
}

variable "gemini_model" {
  description = "Gemini model the worker uses."
  type        = string
  default     = "gemini-2.5-flash"
}

variable "container_image" {
  description = "Worker container image. The default is Google's hello-world placeholder so the first apply succeeds. Replace it with your own image once you have built one."
  type        = string
  default     = "us-docker.pkg.dev/cloudrun/container/hello"
}

variable "clip_retention_days" {
  description = "Delete objects in the clips bucket after this many days."
  type        = number
  default     = 30
}

variable "bucket_force_destroy" {
  description = "Allow terraform destroy to delete the clips bucket even if it contains objects."
  type        = bool
  default     = false
}

variable "firestore_delete_protection" {
  description = "Enable delete protection on the Firestore database."
  type        = bool
  default     = false
}

variable "billing_account_id" {
  description = "Billing account ID (like 012345-6789AB-CDEF01). Leave empty to skip the budget."
  type        = string
  default     = ""
}

variable "budget_amount_usd" {
  description = "Monthly budget in USD."
  type        = number
  default     = 10
}

variable "finish_line_description" {
  description = "Tells Gemini where the finish line is in the camera picture. Describe your actual line."
  type        = string
  default     = "the vertical line at the center of the frame, between the committee boat and the pin/mark"
}
