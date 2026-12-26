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

Read the `plan` output once. You should see 26 resources to add (24 without the budget): 10 or 11 APIs, two buckets (clips, and the public page),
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
SITE_BUCKET=beercam-yourname-2025-beercam-site   # from: terraform output site_bucket_name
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

python analyze_finish.py gs://$BUCKET/my_test_clip.mp4 --video-start 19:01:10
```
- `--video-start` is the wall-clock time of the clip's first frame. Clips named by
  `capture_window.py` carry this in the filename, so you can leave it out for those.
- A short clip may take 20 to 60 seconds. Output is saved to `crossings.json`.

Open `crossings.json` and compare it with the video. Check the times and the sail
numbers. This is the most important test in the project, so do it on several clips
before you rely on it.

To score, check that `roster.csv` lists your real boats (sail number, colors, LOA,
multihull yes or no, PHRF, and `furling_credit_eligible` yes or no). Divisions are worked
out from these. Review `rules.json` (TCF formula, credits, division limits, start times,
cutoff). Then:
```bash
python score_race.py crossings.json              # summer rules. Add --kind winter for winter
```
Start times come from `rules.json` (summer: 18:45 Slow/Small, 18:50 Fast/Big), so a
clip filmed at another time of day may show boats finishing "before the start". Use
`--start Fast/Big=HH:MM:SS` to match your test. You get a table per division and a `results.json`. Rows marked `PENDING_ID` are boats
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

## Step 8. Load the roster and add the series

The worker reads the fleet and the schedule from Firestore. Put them there from your
machine (the Python setup from Step 5 is needed):

```bash
python admin.py seed-roster roster.csv            # add --prune to drop boats not in the CSV
python admin.py add-series 2025-summer --kind summer --start 2025-03-14 --end 2025-09-26
python admin.py add-series 2025-winter --kind winter --start 2025-11-02 --end 2026-03-08
python admin.py list-series
```

Exact series dates change every year, so add each year's series as the dates are
announced. Series cannot overlap. A clip whose date is outside every series is stored
with status `NO_RACE` and is scored as soon as a series covers the date.

Start times come from `rules.json` (see the README). Dates come from clip file names
(`finish_YYYYMMDD_HHMMSS.mp4`), and both the file names and the start times use the
local clock of the machine that records.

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

**Before the race**
1. Update the roster if the fleet changed: `python admin.py seed-roster`. Guests need a
   roster row, or their finish stays `PENDING_ID`.
2. If the start is postponed or moved, tell the system:
   `python admin.py set-start --division Fast/Big 19:10:00` (use `--date` for another
   day, and `set-cutoff` if the cutoff changes). Summer has two divisions, so
   `--division` is required. Winter has one, so it is not.
3. Start `python capture_window.py` before the first boat. Set `RACE_WINDOW_START` and
   `RACE_WINDOW_END` in `.env` to cover the first start through the cutoff (the
   example file explains the summer and winter values).

**After the finishes**
4. Upload the clips: `gcloud storage cp clips/*.mp4 gs://$BUCKET/`
5. Wait a minute or two, then `python admin.py standings`.
6. Decide who was racing. Every boat that crossed the line is scored unless you say
   otherwise.
   - **Start list.** Ask the course caller who started, in whatever way is easiest: a
     voice memo, a photo of a sign-in sheet, or a text message. Save it on your
     computer and run:
     ```bash
     python admin.py parse-entries start_memo.m4a
     python admin.py parse-entries --text "Second Wind, Gust Buster and 5518 started"
     ```
     It prints the boats it heard, how each matched the roster, anything it could not
     match, and other remarks (such as "Gust Buster retired"). Check that, answer `y`
     to save, and fix anything unmatched with `set-entries --add`. Use `--add` to add to
     an earlier list instead of replacing it. A list is the only way a boat that
     started and retired becomes a DNF.
   - **Stills.** Run `python admin.py review` and open the page it names (under
     `review/DATE/index.html`). It shows three stills for each crossing that needs a
     look, what Gemini saw, and the command for each decision.
   - **Possible non-racers.** A boat flagged `possible_non_racer` looks like it was not
     racing. After looking at the stills, `python admin.py exclude "USA 5518"` if it was
     daysailing, or `python admin.py confirm "USA 5518"` if it was racing. Finalizing
     is blocked until every flagged boat is resolved. Add `--undo` to reverse either.
   - **A boat the video missed.** If someone saw a boat finish that the system did not,
     add it: `python admin.py add-finish "USA 1274" 19:01:13.5`. Use the finish time on
     the clock for that day, with optional decimals. Add `--no-spinnaker` if the boat
     waved a life jacket, and `--note "seen from the committee boat"` to say why. The
     furling credit comes from the roster as usual. The boat is scored like any other
     and marked `added_by_hand`. A boat finishes only once, so if it already has a
     wrong crossing, `dismiss` that one first. To remove an added finish, `dismiss` its
     Event ID (printed when you add it).
   - **Strangers.** An unidentified crossing that is not a racer (a daysailer not in the
     roster): `python admin.py dismiss EVENT_ID`, using the Event column of the
     `PENDING_ID` table.
7. Review the rest. Look at every row with flags and every `PENDING_ID` row. Compare
   against the clip. The `clip_uri` field in `race_results` links each row to its video.
   To resolve a `PENDING_ID` row for a real racer, add the boat to `roster.csv`, run
   `seed-roster`, then `standings`. Rescoring never calls Gemini, so it costs nothing.
8. Freeze the race and update the public page:
   `python admin.py finalize --publish`.
   - It refuses while a finisher is unidentified. Use `--drop-pending` to finalize
     without them, or `dismiss` the ones that are not racers.
   - It refuses without an entry list, because DNFs cannot be known. If nobody has a
     list, use `--no-entries`. Then only boats that finished count as entered, and
     boats that started and retired are not recorded. The public page says "Start list:
     not recorded" for that race.
   - Boats on the entry list that did not finish, or finished after the cutoff, are
     recorded as DNF.
9. Made a mistake? `python admin.py reopen`, fix it, and finalize again.

**Any time**
- `python admin.py series-standings 2025-summer` prints standings and statistics.
- `python admin.py publish` updates the public page. The address is
  `terraform output site_url`. `python admin.py publish --out site/` writes the pages
  to a local folder so you can look at them first.

Manually correcting a Gemini misread (a wrong sail number, say) means editing the
`detected` field of the document in the Firestore console, then running `standings`,
because rescoring rebuilds all computed fields from `detected`.

Known limit: if two clips finish processing at the same moment, a rescore can briefly
show stale rows. Run `python admin.py standings` again to reconcile. Finalizing always
rescores first.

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
| `admin.py` says `No series covers <date>` | Add the series with `admin.py add-series`. Clips already stored with status `NO_RACE` are scored once a series covers their date. |
| `finalize` says finishers are unidentified | Add the boats to the roster and run `seed-roster` and `standings`, or finalize with `--drop-pending`. |
| `finalize` says no entry list | Run `set-entries`, or finalize with `--no-entries`. |
| `set-entries` rejects a sail number | It is not in the roster. Add it to `roster.csv` and run `seed-roster`. |
| `add-finish` says a boat is not in the roster | Add it to `roster.csv` and run `seed-roster`. |
| An added finish shows as a duplicate | The boat already has another crossing that day. `dismiss` the wrong one (the warning prints its Event ID). |
| `finalize` says the video suggests boats were not racing | Run `admin.py review`, look at the stills, then `exclude` or `confirm` each boat. |
| `parse-entries` lists a boat under "Needs a person" | It is not in the roster, the name is too far from any roster name, or it matched two boats. Fix the roster or use `set-entries --add "USA 1301"`. |
| `parse-entries` says HEIC is not supported | Convert the photo to JPEG, or switch the phone camera to "Most Compatible" format. |
| `review` shows "No frames" | The clip was not in `clips/` and could not be downloaded. Run it where the clips are, or check access to the clips bucket. |
| Boats show `finished_before_start` | The crossing is earlier than the boat's division start. Check the start times with `show-race`, and the clip's start time in its file name. |
| `terraform apply` fails making the public bucket readable | An organization policy (domain restricted sharing) may forbid `allUsers`. Ask the organization admin, or host the page elsewhere with `publish --out`. |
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
