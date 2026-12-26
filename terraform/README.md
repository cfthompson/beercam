# BEERCAM Terraform

Provisions the serverless Google Cloud side of BEERCAM with the `hashicorp/google`
provider.

```
clips (.mp4) ──> GCS bucket ──(object finalized)──> Eventarc ──> Cloud Run (scales to zero)
                 30-day delete                                         │
                                                       Vertex AI (Gemini) + Firestore
```

| File | Creates |
|---|---|
| `main.tf` | Provider, and the required APIs (Cloud Run, Vertex AI, Cloud Storage, Firestore, Eventarc, Cloud Build, Artifact Registry, plus Pub/Sub, Resource Manager and IAM as dependencies) |
| `storage.tf` | `<project_id>-beercam-clips` bucket (private) with a 30-day delete rule |
| `site.tf` | `<project_id>-beercam-site` bucket, publicly readable, for the standings page |
| `firestore.tf` | `(default)` Firestore database in Native mode |
| `cloud_run.tf` | `beercam-worker` service account, Cloud Run v2 service (0 to 3 instances), Eventarc trigger |
| `billing.tf` | Optional $10/month budget with 50% and 100% alerts |
| `outputs.tf` | Clips bucket, Cloud Run URL, service account email, site bucket and URL |

## Prerequisites

- A GCP project with billing enabled, and Owner (or equivalent) on it.
- [Terraform](https://developer.hashicorp.com/terraform/install) 1.5 or newer.
- [gcloud CLI](https://cloud.google.com/sdk/docs/install).
- For the budget only: Billing Account Administrator on the billing account.

## Deploy

```bash
# 1. Log in. Terraform uses these Application Default Credentials.
gcloud auth login
gcloud auth application-default login

# 2. Configure.
cd terraform
cp terraform.tfvars.example terraform.tfvars
#    edit terraform.tfvars: set project_id, and billing_account_id for the budget

# 3. Initialize and review.
terraform init
terraform plan

# 4. Apply.
terraform apply
```

Or skip the tfvars file:

```bash
terraform apply -var project_id=my-project -var billing_account_id=012345-6789AB-CDEF01
```

Find your billing account ID with `gcloud billing accounts list`.

After apply, `terraform output` prints the bucket names, Cloud Run URL, service account
email and the public page address (`site_url`).

If the first apply fails with a permissions error on Eventarc or Pub/Sub right after
APIs are enabled, wait a minute and run `terraform apply` again. New API service
agents take a short time to appear.

## Try it

```bash
BUCKET=$(terraform output -raw clips_bucket_name)
gcloud storage cp ../clips/finish_20250614_183512.mp4 gs://$BUCKET/
gcloud run services logs read beercam-worker --region us-east1 --limit 20
```

Until you deploy your own image, the service runs Google's hello-world placeholder,
which accepts the event and does nothing.

## Things to know

- **Deploying the worker.** The code is in the repository root (`worker.py`,
  `Dockerfile`). Deploy it with `gcloud run deploy beercam-worker --source . --region us-east1`
  (see `docs/DEPLOY.md`). Terraform ignores image changes and the deploy keeps the
  service account, settings and environment variables Terraform set.
- **The trigger cannot filter on `.mp4`.** Eventarc's direct Cloud Storage events can
  filter on event type and bucket only, not on file name. The worker skips any
  object that does not end in `.mp4`.
- **The service is private.** Only the `beercam-trigger` service account can invoke
  it. To call it by hand:
  `curl -H "Authorization: Bearer $(gcloud auth print-identity-token)" $(terraform output -raw cloud_run_service_url)`
  (your own account also needs `roles/run.invoker`).
- **Vertex AI location.** Defaults to `us-central1` (`vertex_location`) while
  everything else is in `us-east1`. Change it if you need Gemini in another region.
- **Firestore.** The region is fixed once created. The free tier applies to the
  `(default)` database, one per project. Collections (`roster`, `race_results`) appear
  on first write. The roster stores `phrf`, not `tcf`.
- **The standings page is public.** `site.tf` makes the site bucket readable by anyone
  with the URL (not listable). `python admin.py publish` writes the pages there. They show
  boat names, sail numbers and results, never clip links. If an organization policy
  blocks `allUsers`, the apply fails on that one resource. Ask the organization admin,
  or skip public hosting and use `publish --out` instead.
- **Clips expire.** Objects are deleted after `clip_retention_days` (30). Keep
  copies of anything you want longer, such as clips for a protest.
- **The budget only alerts.** It emails billing admins at 50% and 100% of $10. It
  does not stop spending.
- **Deleting.** `terraform destroy` removes the bucket only if it is empty, unless
  `bucket_force_destroy = true`. APIs stay enabled.
- **State.** State is local (`terraform.tfstate`, git-ignored). Move it to a GCS
  backend if more than one person will run Terraform.

## Variables

| Name | Default | Purpose |
|---|---|---|
| `project_id` | required | Target project |
| `region` | `us-east1` | Cloud Run, bucket, Eventarc, Firestore |
| `vertex_location` | `us-central1` | Where the worker calls Gemini |
| `gemini_model` | `gemini-2.5-flash` | Passed to the worker as `GEMINI_MODEL` |
| `container_image` | Google hello placeholder | Worker image |
| `finish_line_description` | center vertical line | Tells Gemini where the finish line is |
| `clip_retention_days` | `30` | Bucket lifecycle delete age |
| `billing_account_id` | `""` | Set to create the budget |
| `budget_amount_usd` | `10` | Monthly budget |
| `bucket_force_destroy` | `false` | Allow deleting a non-empty bucket |
| `firestore_delete_protection` | `false` | Protect the database from deletion |
