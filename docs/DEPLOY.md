# Build and deploy BEERCAM from scratch

A step-by-step guide for someone with a Google Cloud account who has never deployed
anything in it. Commands are for Linux (Debian/Ubuntu). Expect 45 to 90 minutes the
first time.

## What you are building

```
camera ─> capture_window.py ─> clips/*.mp4 ──(you upload)──> Cloud Storage bucket
                                                                   │ new .mp4
                                                               Eventarc
                                                                   ▼
                              Firestore <── worker (Cloud Run) ──> Gemini on Vertex AI
                       roster, races, race_results
```

Uploading a clip to the bucket is all it takes. The worker analyzes the clip, stores
each crossing in Firestore, and rescores the whole race day. You read the standings
with `python admin.py standings`. `capture_window.py` does not upload by itself yet, so
for now you copy clips to the bucket with `gcloud storage cp`.

## What it costs

Your free-trial credit has expired, so everything below bills your card. Most of
BEERCAM stays inside the permanent free allowances. The exception is Gemini.

| Service | Cost for this project |
|---|---|
| Cloud Run | Scales to zero. Idle cost is $0. A small monthly free allowance also applies. |
| Cloud Storage | Free for the first 5 GB in `us-east1`. Clips are deleted after 30 days. |
| Firestore | Free daily quota (1 GiB stored, 50,000 reads and 20,000 writes per day). |
| Eventarc, Pub/Sub | Pennies or less at this volume. |
| Cloud Build, Artifact Registry | Free monthly allowance covers a few builds and a small image. |
| **Vertex AI (Gemini 2.5 Flash)** | **Pay per use. No free tier.** |

My estimate for Gemini is around one cent per 15-second clip analyzed, so a race night
with 20 clips is roughly 20 cents. That is an estimate from the published token rates
and may be off by a few times. Check the current numbers:
<https://cloud.google.com/vertex-ai/generative-ai/pricing> and
<https://cloud.google.com/free/docs/free-cloud-features>.

Two protections are built in: the motion trigger in `capture_window.py` limits clips
to 200 per day by default, and an optional $10 budget alerts you by email. A budget
**alerts but does not stop spending**. Step 4 sets it up. Check your bill after the
first week.

---

## Step 1. Install the tools

You need `git`, Python, the `gcloud` CLI and Terraform.

```bash
# Python: this project targets 3.11 or newer.
python3 --version
```
If that prints something older than 3.11, install a newer one. On Ubuntu 22.04:
```bash
sudo add-apt-repository ppa:deadsnakes/ppa
sudo apt update
sudo apt install python3.11 python3.11-venv
```
(The code was tested on 3.10 and uses nothing newer, but 3.11 is the target.)

```bash
# gcloud CLI
sudo snap install google-cloud-cli --classic
gcloud --version
```
Other install options: <https://cloud.google.com/sdk/docs/install>

```bash
# Terraform (HashiCorp apt repository)
wget -O- https://apt.releases.hashicorp.com/gpg | sudo gpg --dearmor -o /usr/share/keyrings/hashicorp-archive-keyring.gpg
echo "deb [signed-by=/usr/share/keyrings/hashicorp-archive-keyring.gpg] https://apt.releases.hashicorp.com $(lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/hashicorp.list
sudo apt update && sudo apt install terraform
terraform version
```

## Step 2. Create a Google Cloud project with billing

Everything in Google Cloud lives in a project. Make a new one for BEERCAM so you can
delete it cleanly later.

```bash
gcloud auth login          # opens a browser. Add --no-launch-browser on a headless machine

# Pick a globally unique ID: lowercase letters, digits, hyphens. Example below.
export PROJECT_ID=beercam-yourname-2025
gcloud projects create $PROJECT_ID --name="BEERCAM"

# Find your billing account ID, then link it to the project.
gcloud billing accounts list
export BILLING_ID=012345-6789AB-CDEF01      # copy yours from the list above
gcloud billing projects link $PROJECT_ID --billing-account=$BILLING_ID

gcloud config set project $PROJECT_ID
```

Billing must be linked before Terraform can enable most services. If
`gcloud billing accounts list` prints nothing, add a payment method at
<https://console.cloud.google.com/billing> first.

Keep `PROJECT_ID` and `BILLING_ID` handy. Terraform will use them.

## Step 3. Give Terraform and Python your credentials

Two logins are needed. `gcloud auth login` (done above) is for the `gcloud` command.
Application Default Credentials (ADC) are what Terraform and the Python scripts use.

```bash
gcloud auth application-default login
gcloud auth application-default set-quota-project $PROJECT_ID
```

Your account needs enough permission to create things. If you created the project, you
are its Owner and this is fine. For the budget in Step 4, you also need permission on
the billing account (Billing Account Administrator, which the account creator has).

## Step 4. Deploy the infrastructure with Terraform

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars
```
Edit `terraform.tfvars`:
```hcl
project_id         = "beercam-yourname-2025"
billing_account_id = "012345-6789AB-CDEF01"   # creates the $10 budget alert. Remove to skip
```

Then:
```bash
terraform init      # downloads the Google provider
terraform plan      # shows what will be created. Nothing changes yet
terraform apply     # type "yes" when asked
```

Read the `plan` output once. You should see 24 resources to add (22 without the budget): 10 or 11 APIs, a bucket,
a Firestore database, two service accounts, IAM bindings, a Cloud Run service, an
Eventarc trigger and the budget. `apply` takes 3 to 6 minutes.

If it fails, see Troubleshooting at the end. Most first-time failures are fixed by
running `terraform apply` again a minute later.

When it finishes:
```bash
terraform output
```
You get the bucket name, the Cloud Run URL and the worker's service account email.
Verify the pieces exist:
```bash
gcloud storage buckets list --filter="name~beercam"
gcloud run services list --region us-east1
gcloud eventarc triggers list --location us-east1
gcloud firestore databases list
```

## Step 5. Set up the Python project

From the repository root:
```bash
cd ..
python3.11 -m venv .venv          # or python3 if it is 3.11+
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
cp roster.example.csv roster.csv
```
Edit `roster.csv` to list your real boats (`roster.csv` is git-ignored, so your fleet stays out of the repository). Edit `.env`. Set only these for Vertex AI:
```
GOOGLE_GENAI_USE_VERTEXAI=true
GOOGLE_CLOUD_PROJECT=beercam-yourname-2025
GOOGLE_CLOUD_LOCATION=us-central1
GEMINI_MODEL=gemini-2.5-flash
```
Leave `GEMINI_API_KEY` empty. The camera settings further down the file are covered in
Step 10.

## Step 6. Score a test race from the command line

You need a short video of boats crossing a line. A phone clip of anything sailing past
a fixed point works for a first test. Keep it under 30 seconds.

Clips over about 18 MB cannot be sent directly, so upload to the bucket and pass the
`gs://` address. This is also how the real flow works.

```bash
BUCKET=$(terraform -chdir=terraform output -raw clips_bucket_name)
gcloud storage cp my_test_clip.mp4 gs://$BUCKET/

python analyze_finish.py gs://$BUCKET/my_test_clip.mp4 \
    --race-start 18:30:00 --video-start 18:41:10
```
- `--race-start` is the wall-clock time the race started.
- `--video-start` is the wall-clock time of the clip's first frame. Clips named by
  `capture_window.py` carry this in the filename, so you can leave it out for those.
- A short clip may take 20 to 60 seconds. Output is saved to `crossings.json`.

Open `crossings.json` and compare it with the video. Check the times and the sail
numbers. This is the most important test in the project, so do it on several clips
before you rely on it.

To score, check that `roster.csv` lists your real boats (sail number, colors,
division, PHRF, and `furling_credit_eligible` yes or no). Review `rules.json` for this
season (TCF formula, credit percentages, which divisions get the no-spinnaker
credit). Then:
```bash
python score_race.py crossings.json
```
You get a table per division and a `results.json`. Rows marked `PENDING_ID` are boats
the system could not identify. Rows with flags need a person to check them.

If a result is wrong, fix the field in `crossings.json` and run `score_race.py` again.
It costs nothing to re-score.

## Step 7. Build and deploy the worker

The worker is `worker.py`, packaged by the `Dockerfile` in the repository root. Cloud
Build builds it in Google's cloud, so you do not need Docker on your machine.

```bash
gcloud run deploy beercam-worker --source . --region us-east1
```
- The first time, it asks to create an Artifact Registry repository named
  `cloud-run-source-deploy`. Answer `Y`.
- It takes 3 to 6 minutes. Terraform already set the service account, scaling and
  environment variables. The deploy keeps them and replaces only the container image.
- If the build fails with a permissions error, see Troubleshooting.

Check it:
```bash
gcloud run services describe beercam-worker --region us-east1 --format="value(status.latestReadyRevisionName)"
```

## Step 8. Load the roster and set the race start

The worker reads the fleet from Firestore and the race start time from a per-date
document. Put them there from your machine (the Python setup from Step 5 is needed):

```bash
python admin.py seed-roster roster.csv            # add --prune to drop boats not in the CSV
python admin.py set-race-start 18:30:00           # for today. Use --date YYYY-MM-DD otherwise
```

Dates come from clip file names (`finish_YYYYMMDD_HHMMSS.mp4`), and both the file
names and the race start use the clock of the machine that records. Use the same
local time for both.

You can set the race start before or after clips arrive. Clips that arrive first are
stored as `NO_RACE_START` and are scored the moment you set it.

## Step 9. Test the whole chain

Upload a clip whose name has a timestamp. Use a short test video, renamed:
```bash
BUCKET=$(terraform -chdir=terraform output -raw clips_bucket_name)
gcloud storage cp my_test_clip.mp4 gs://$BUCKET/finish_$(date +%Y%m%d_%H%M%S).mp4

gcloud run services logs read beercam-worker --region us-east1 --limit 30
```
Within a minute the logs should show `analyzing gs://...` and then
`N crossing(s) stored`. Then:
```bash
python admin.py standings
```
This rescores today from Firestore and prints the same tables as `score_race.py`. You
can also open the `race_results` collection in the console:
<https://console.cloud.google.com/firestore/databases/-default-/data>

How the worker behaves, so the logs make sense:
- Files that do not end in `.mp4`, or whose names have no timestamp, are skipped.
- Each clip is analyzed once. Eventarc may deliver an event twice, and a ledger in the
  `clips` collection stops a second Gemini call.
- A temporary failure (Gemini busy, network) is retried up to 3 attempts in total. A
  permanent one (permission denied, bad request) is marked `failed` right away. This
  protects your bill from retry loops.
- To process a failed clip again after fixing the cause:
  ```bash
  python admin.py reset-clip finish_20250614_183512.mp4
  gcloud storage cp gs://$BUCKET/finish_20250614_183512.mp4 gs://$BUCKET/finish_20250614_183512.mp4
  ```
  The second command rewrites the object, which triggers a new event.

## Step 10. Record clips from a camera

`capture_window.py` watches a camera stream and saves a 15-second clip when something
moves at the finish line, only during the hours you set.

1. Find your camera's stream address (usually `rtsp://user:password@camera-ip:554/...`,
   see your camera's manual) or use a USB camera index such as `0`.
2. Edit `.env`: `VIDEO_SOURCE`, `RACE_WINDOW_START`, `RACE_WINDOW_END`.
3. Set the ROI, a narrow vertical strip at the finish line, as fractions of the frame
   (`ROI_X_MIN`, `ROI_X_MAX`). Aim the camera roughly in line with the finish line.
4. Try it outside race hours first:
   ```bash
   python capture_window.py --ignore-window
   ```
   Walk or drive a boat-sized object through the strip and watch for files in
   `clips/`. Adjust `MOTION_MIN_RATIO` if it triggers on waves and glare, or misses
   boats.
5. For a race, start it before the first boat and leave it running:
   ```bash
   python capture_window.py
   ```
6. Upload the clips (during or after the race):
   ```bash
   gcloud storage cp clips/*.mp4 gs://$BUCKET/
   ```

Keep the file names unchanged. The name carries the clip's start time.

## Step 11. A race night, start to finish

1. Before the race: `python admin.py seed-roster` if the fleet changed, then
   `python admin.py set-race-start HH:MM:SS` once the start gun time is known.
2. Start `python capture_window.py` before the first boat.
3. After the finishes, upload the clips: `gcloud storage cp clips/*.mp4 gs://$BUCKET/`
4. Wait a minute or two, then `python admin.py standings`.
5. Review before posting. Look at every row with flags, and every `PENDING_ID` row.
   Compare against the clip. The `clip_uri` field in `race_results` links each row to
   its video.
6. Fix mistakes in the Firestore console or by editing the roster and rerunning
   `admin.py standings`. For example, adding a missing boat to `roster.csv`, then
   `seed-roster` and `standings`, resolves its `PENDING_ID` rows. Rescoring never
   calls Gemini, so it costs nothing.

Known limits: if two clips finish processing at the same moment, a rescore can briefly
show stale rows. Run `python admin.py standings` again to reconcile. Manually
correcting a Gemini misread (a wrong sail number, say) means editing the `detected`
field of the document in the console, then running `standings`, because rescoring
rebuilds all computed fields from `detected`.

## Step 12. Cost control and cleanup

- **Look at your costs.** <https://console.cloud.google.com/billing> then Reports.
  Do this after the first test, then weekly.
- **Budget emails** arrive at 50% and 100% of $10. They do not stop anything.
- **Emergency stop.** Unlink billing, which halts all paid services in the project:
  ```bash
  gcloud billing projects unlink $PROJECT_ID
  ```
- **Remove everything Terraform made:**
  ```bash
  cd terraform
  terraform destroy
  ```
  This fails if the bucket still holds clips. Empty it first
  (`gcloud storage rm -r gs://$BUCKET/**`), or set `bucket_force_destroy = true` and
  apply before destroying. APIs stay enabled, which costs nothing.
- **Remove the whole project.** This is the cleanest option and is recoverable for 30
  days:
  ```bash
  gcloud projects delete $PROJECT_ID
  ```

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Billing account for project ... is not found` or `BILLING_DISABLED` | Billing not linked. Re-run the `gcloud billing projects link` command in Step 2. |
| `Error 403: ... has not been used in project ... or it is disabled` right after enabling APIs | API change not propagated. Wait 1 to 2 minutes and re-run `terraform apply`. |
| Eventarc or Pub/Sub permission error on the first apply | Service agents appear a short while after the APIs are enabled. Wait a minute, re-run `terraform apply`. |
| `Error 403` on `cloudresourcemanager` or `serviceusage` | Run `gcloud auth application-default set-quota-project $PROJECT_ID`, and confirm you own the project. |
| Bucket name already exists | Bucket names are global and the name is `<project_id>-beercam-clips`. Choose a different project ID. |
| `Database already exists` | The project already has a `(default)` Firestore database. Import it with `terraform import google_firestore_database.default "projects/$PROJECT_ID/databases/(default)"`, or use a fresh project. |
| Budget creation fails with a permission error | You need Billing Account Administrator on the billing account. Leave `billing_account_id` empty to skip the budget, and set the alert in the console instead. |
| `gcloud run deploy --source` fails with `PERMISSION_DENIED` during the build | Newer projects do not let the default build account build. Grant it: `PN=$(gcloud projects describe $PROJECT_ID --format='value(projectNumber)')` then `gcloud projects add-iam-policy-binding $PROJECT_ID --member=serviceAccount:$PN-compute@developer.gserviceaccount.com --role=roles/cloudbuild.builds.builder`, wait a minute, and deploy again. |
| Worker logs `skipped: ... has no timestamp in its name` | The clip is not named `finish_YYYYMMDD_HHMMSS.mp4`. Rename it and re-upload. |
| `admin.py standings` says no race start is set | Run `python admin.py set-race-start HH:MM:SS --date YYYY-MM-DD` for the clip's date. |
| Rows in `race_results` have `status: NO_RACE_START` | Same as above. They are scored when the race start is set. |
| A clip shows `failed` in the `clips` collection | Read its `error` field. After fixing the cause, use `admin.py reset-clip` and rewrite the object (Step 9). |
| Worker logs `Unparseable model output` | Gemini returned something that did not match the schema. It retries up to 3 attempts, then marks the clip failed. |
| Worker returns 403 from Vertex AI or Firestore | Terraform grants `aiplatform.user` and `datastore.user` to `beercam-worker`. Check `gcloud run services describe beercam-worker --region us-east1` shows that service account. |
| `analyze_finish.py`: `GOOGLE_CLOUD_PROJECT must be set` | `.env` missing or not in the directory you ran from. |
| `403` or `PERMISSION_DENIED` from Vertex AI | Run `gcloud auth application-default login` again. Check the `aiplatform.googleapis.com` API is enabled: `gcloud services list --enabled`. |
| `404 ... model not found` | The model is not available in `GOOGLE_CLOUD_LOCATION`. Use `us-central1`, or check the model's supported regions. |
| `too large to send inline` | Upload the file with `gcloud storage cp` and pass the `gs://` address. |
| Crossing times look off by a second or more | Raise `--fps` (try 8), describe the line better with `--line-description`, and confirm `--video-start` is right. |
| `capture_window.py` saves nothing | Run with `--ignore-window` to rule out the schedule, widen the ROI, lower `MOTION_MIN_RATIO`. Check the stream address opens in VLC. |
| `capture_window.py` saves too many clips | Narrow the ROI, raise `MOTION_MIN_RATIO`, or raise `--min-frames`. The daily cap protects your bill. |
