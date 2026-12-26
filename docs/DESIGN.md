# BEERCAM Design

## Goal

Score a sailboat race automatically from finish-line video. The system records
only when boats are likely to be finishing, asks a multimodal model to report each
crossing with a time and identity, and turns those reports into corrected-time
standings. A person stays in the loop for anything uncertain.

## Scope

In scope: clip capture, crossing detection, roster matching, time-on-time scoring,
JSON and terminal output.

Out of scope for now: a web UI for results, race start detection, multi-race series scoring,
automatic upload to GCS from the camera machine, rule enforcement (touched marks, OCS), and time-on-distance
scoring (the code is structured to allow it, see below).

## Architecture

```
camera/RTSP ─> capture_window.py ─> clips/finish_YYYYMMDD_HHMMSS.mp4
                                               │
                                               ▼
                           analyze_finish.py ─> crossings.json
                                               │
                  roster.csv ─> score_race.py ─> results.json + table
```

Each stage communicates through files, so stages can run separately, be re-run
after a fix, and be tested with synthetic input. Stage 1 is cheap and local. Stage
2 is the only one that costs money. Stage 3 is pure Python with no cloud calls.

## Components

### capture_window.py (cost guardrail)

Sending hours of continuous video to Gemini is wasteful. Most of the day nothing
crosses the line.

- **Race window.** Outside `--window` the stream is closed and the process sleeps.
  A clip in progress at window end is allowed to finish. Windows that span
  midnight are supported.
- **ROI.** A vertical strip, defined as fractions of frame width and height, so
  it survives a change of camera resolution. Only the ROI is analyzed.
- **Motion detection.** Gaussian blur, OpenCV MOG2 background subtraction,
  threshold to drop shadow pixels, morphological open to drop speckle. Motion is
  the fraction of ROI pixels changed.
- **Debounce.** The ratio must exceed `--min-ratio` for `--min-frames` consecutive
  frames. The first `--warmup-frames` frames only train the background.
- **Pre-roll.** A ring buffer of recent frames is written at the start of each clip
  so the approach to the line is included.
- **Clip.** Fixed length (default 15 s) counted in frames. The buffer is cleared
  after each clip so clips do not overlap. Boats finishing back to back fall in the
  same clip.
- **Daily cap.** `--max-clips-per-day` limits cost if something goes wrong, for
  example a flickering light.
- **Naming.** `finish_YYYYMMDD_HHMMSS.mp4`, using the wall-clock time of the first
  frame written (the pre-roll start). This is how later stages learn the clip's
  start time.
- **Resilience.** A failed read on a live stream closes and reopens it. A file
  source ends the run at end of file. SIGINT and SIGTERM close the writer cleanly.

### analyze_finish.py (Gemini)

- **SDK and backends.** `google-genai` (`from google import genai`). Vertex AI when
  `GOOGLE_GENAI_USE_VERTEXAI=true`, otherwise Google AI Studio with
  `GEMINI_API_KEY`. The backend is chosen explicitly in `make_client()` rather than
  left to SDK environment detection, so a stray variable cannot switch it silently.
- **Model.** `gemini-2.5-flash` by default, overridable with `--model` or
  `GEMINI_MODEL`.
- **Input handling.**
  - `gs://` on Vertex: passed by reference.
  - Local file on Vertex: sent inline, capped at about 18 MB because the request
    limit is about 20 MB. Larger files produce an error that says to upload to GCS.
  - Local file on AI Studio: uploaded with the Files API, polled until active,
    deleted afterward.
  - `gs://` on AI Studio: rejected with a clear error.
- **Frame rate.** `VideoMetadata(fps=4)`. The API default of 1 fps can miss the
  instant of a close finish. Raise it for tight finishes, lower it to save tokens.
- **Structured output.** `response_mime_type="application/json"` with a Pydantic
  `response_schema` (`FinishAnalysis` containing `CrossingEvent` items). The model
  cannot return free text, and the result is validated on parse. `temperature=0`.
- **Schema.**
  `crossing_offset_seconds` (float), `sail_number` (string or null),
  `boat_name` (string or null), `visual_description` (string),
  `confidence` (`high`/`medium`/`low`), `overlap_warning` (bool).
- **Prompt rules.**
  - The finish instant is the bow crossing the line, not first appearance and not
    stern clearing.
  - Report every boat that crosses, ignoring committee, mark-set and spectator
    boats.
  - Silhouette and glare: describe by hull shape, rig, sail shape and spinnaker
    color, say so in the description, and lower the confidence.
  - Never guess a sail number or name. Partial reads become `null`, with the
    visible part in the description.
  - `overlap_warning` is set on both boats when two cross within 1 second or one
    blocks the other.
  - Output sorted by time.
- **Finish line description.** Passed as `--line-description` because the model
  needs to know which line to watch. The default assumes a vertical line at frame
  center.
- **Credit signal.** One extra field feeds scoring: `life_jacket_waved` (boolean),
  plus a short `credit_notes`. The prompt tells the model to attribute a waved life
  jacket to the boat whose crew waves it. Roller furling is deliberately not
  detected from video: jibs are often doused in favor of the spinnaker at the finish,
  so the video would not show the furler when it matters.
- **Output file.** `crossings.json` holds `video`, `model`, `race_start`,
  `video_start` and the sorted `crossings`.

### score_race.py

**Time model.** Gemini reports time relative to the clip. The race start is a
wall-clock time. So:

```
finish_clock    = video_start + crossing_offset_seconds
elapsed_seconds = (finish_clock - race_start) mod 86400
corrected       = elapsed_seconds * tcf
```

`video_start` comes from the clip file name or `--video-start`. This is why
`capture_window.py` encodes the time in the file name. The modulo tolerates a race
that crosses midnight.

**TCF and rules.** TCF is computed from the roster's PHRF rating as
`650 / (550 + PHRF)`, so a faster boat (lower PHRF) has a higher TCF. The numerator
and offset are in `rules.json` because the formula could change between seasons.
Corrected time is elapsed x effective TCF. The sample roster's PHRF values are
illustrative. Use your club's real ratings.

**Credits.** Credits are percentages off the TCF:

```
credit%        = combine(earned credits)          # additive by default
effective TCF  = base TCF * (1 - credit% / 100)
corrected      = elapsed * effective TCF
```

- *Roller furling, 2%.* Earned when the roster says `furling_credit_eligible = yes`.
  This is roster-only. It also carries the exemptions (recessed drum, PHRF already
  includes the furler), which cannot be seen on video anyway. Applies to every
  division.
- *No spinnaker, 4%.* Earned when Gemini reports `life_jacket_waved = true` and the
  boat's division is listed in `applies_to_divisions` (default `Spinnaker`).
- *Stacking.* `additive` by default (6% for both). `multiplicative` is available.
- *Uncertainty favors no credit.* A missing or false life-jacket reading awards
  nothing.
- *The video-detected credit is flagged* `credit:no_spinnaker` for human
  verification, because 4% can reorder a close finish. The roster-driven furling
  credit is not flagged.
- *Credit signals on unidentified boats* are kept on the `PENDING_ID` row so they can
  be applied after identification.
- *Corrections.* Edit the fields in `crossings.json` and re-run the scorer.

**Rules file and code boundary.** `rules.json` holds season values (formula
constants, credit percentages, eligible divisions, stacking). `scoring_rules.py`
holds the method-specific math behind three functions: `base_tcf`,
`combine_credits` and `corrected_seconds`. `score_race.py` calls only those.

### Time-on-distance (not implemented)

The club might return to time-on-distance, where credits are seconds per mile
rather than percentages. `scoring_rules.py` rejects `scoring_method` values other
than `time_on_time` with a clear message. Adding it involves:

1. A `--distance-nm` argument or per-division course length. Nothing in the pipeline
   captures course length today.
2. A `seconds_per_mile` value on each credit in `rules.json`, in place of `percent`.
3. A corrected time of `elapsed - (PHRF + credit_spm) * distance_nm`. A credit
   increases the allowance, which lowers corrected time, matching the sign of the
   percentage credit.
4. A new `corrected_seconds` and `combine_credits` in `scoring_rules.py`. Credit
   detection and matching in `score_race.py` do not change.

**Matching** runs in this order, and the first hit wins:

1. Sail number, normalized by uppercasing, dropping non-alphanumerics and stripping a
   leading country prefix. A sail number that is not in the roster falls through
   to the next step because it may be a misread.
2. Boat name, normalized by lowercasing and dropping non-alphanumerics.
3. Visual description. The roster hull color and sail color must both appear as
   whole words, and exactly one roster boat may fit. Zero or several fits means no
   match. This is deliberately strict because a wrong auto-assignment is worse than
   a pending one.

**Unknown boats.** Never fail and never drop. Unmatched crossings are emitted as
`PENDING_ID` with exact finish time, elapsed time, whatever identity Gemini gave,
the description, confidence and flags.

**Duplicates.** Events are processed in finish order. The first match for a roster
boat is its finish. Later matches to the same boat become `PENDING_ID` with a
`duplicate_of:<boat>` flag, since a boat finishes once and a second hit is most
likely a double detection or a misidentification.

**Multiple clips.** `score_race.py` accepts several crossings files and merges them
by finish clock time.

**Output.** One table per division, sorted by corrected time with places, a
`PENDING_ID` table, and `results.json` with `standings` (by division) and
`pending_id`. Flags carry low and medium confidence, overlap and visual-match
warnings through to the results.

### worker.py, firestore_store.py, admin.py (cloud flow)

**Flow.** Eventarc posts a CloudEvent to the Cloud Run service whenever an object is
finalized in the clips bucket. `worker.py` then:

1. Ignores anything that is not a finalized `.mp4` in the expected bucket, or whose
   name has no `finish_YYYYMMDD_HHMMSS` timestamp (the date and video start time come
   from the name).
2. Claims the clip in the `clips` ledger.
3. Calls `analyze_video` on the `gs://` URI. The same function the CLI uses.
4. Replaces the clip's documents in `race_results`.
5. Rescores the whole race date with `rescore_day`, using the same `score()` as
   `score_race.py`.
6. Marks the clip done.

**Why rescore the whole day.** Duplicate detection and finish order span clips, so a
new clip can change the status of rows from earlier clips. Rescoring is cheap and
involves no Gemini call.

**Retry policy.** Eventarc retries any non-2xx response for hours, and every retry
could be a paid Gemini call, so the worker decides deliberately:

| Situation | Response | Why |
|---|---|---|
| Not an `.mp4`, wrong bucket, unreadable name | 200 | Retrying cannot help |
| Clip already `done` or `failed` | 200 | Duplicate event |
| Clip being processed (lease under 10 min) | 503 | Redeliver after the first one finishes |
| Permanent API error (400, 403, 404), or bad configuration | 200, clip `failed` | Retrying cannot help |
| Anything else | 500 until 3 attempts, then 200 and `failed` | Transient. Capped to bound cost |

`decide_claim` is a pure function, so these rules are unit tested without Firestore.
The ledger's claim runs in a Firestore transaction.

**Data model.**

| Collection | Document | Written by |
|---|---|---|
| `roster` | One boat. ID derived from the sail number. | `admin.py seed-roster` |
| `races` | One date (`YYYY-MM-DD`): `race_start` | `admin.py set-race-start` |
| `race_results` | One crossing. `detected` holds Gemini's raw output. Other fields hold the clip link and scoring outcome (`status` of `SCORED`, `PENDING_ID` or `NO_RACE_START`). | Worker, and every rescore |
| `clips` | One clip: status, attempts, error, lease time | Worker |

All scoring outcome fields are derived from `detected`, the roster, the race start and
the rules, so they can be recomputed at any time. A manual correction belongs in
`detected`, not in the computed fields.

**Time zones.** Clip names and the race start are both in the recording machine's local
time, with no zone attached, as in the command-line tools. A race across midnight
is not supported by the date logic.

**Known limitation.** Two clips finishing at the same moment can each rescore from a
view that lacks the other's rows, so the last write wins and some rows may be stale
until the next rescore. `admin.py standings` rescores on demand. Fixing this properly
means serializing rescoring per date, for example with a Firestore transaction or a
concurrency limit of 1.

**Packaging.** The `Dockerfile` is in the repository root so that
`gcloud run deploy --source .` finds it. It copies only the modules the worker
imports, uses gunicorn with one process and 8 threads (requests wait on Gemini), and
leaves the request time limit to Cloud Run (300 s). OpenCV is not installed in the
image.

### beercam_common.py

Time helpers with no heavy imports, so `score_race.py` runs without the Gen AI
SDK or OpenCV installed (it still needs the standard library only).

## Key design decisions

| Decision | Reason | Trade-off |
|---|---|---|
| File-based pipeline stages | Each stage is testable and re-runnable. A bad Gemini result does not require re-recording. | No streaming. Results arrive per clip. |
| Motion gate before Gemini | Cuts video sent to the API to the moments that matter. | A missed trigger means a missed finish. ROI and thresholds need field tuning. |
| Clip start time in file name | No sidecar file to lose. | File name is load-bearing. Renamed files need `--video-start`. |
| Strict schema, `temperature=0` | Parseable, repeatable output. | None significant. |
| `null` over guessing identity | A wrong sail number silently scores the wrong boat. | More `PENDING_ID` rows for a human. |
| Strict visual matching | Avoids wrong auto-assignment between near-identical boats (two J/105s with white sails). | More boats left pending. |
| 4 fps sampling | Finishes can be decided by fractions of a second. | More tokens per clip than the 1 fps default. |
| Explicit backend selection | Predictable behavior across dev (AI Studio) and prod (Vertex). | Slightly more code than `genai.Client()`. |
| Season rules in `rules.json`, math in `scoring_rules.py` | The TCF formula and credits can change by season, and the method might change someday. | Only a fixed set of credit names is supported. A new credit needs code. |
| Furling credit from the roster only | Jibs are often doused at the finish, and exemptions are invisible to video. | Someone must keep the roster correct. |
| Pydantic schema as source of truth | One definition drives the API schema and validation. | Schema changes must stay in sync with `score_race.py`. |

## Accuracy and risks

- **Timestamp accuracy is unverified.** Gemini's video timestamps are approximate
  and its sense of "bow crosses a line" depends on camera angle and the line
  description. Validate on recorded races with known results, and consider a
  tolerance below which scoring flags a tie or near-tie for human review.
- **Camera geometry.** A finish line seen at a shallow angle makes the crossing
  moment ambiguous. Place the camera roughly in line with the finish line.
- **Frame rate drift.** Clip duration and offsets assume the nominal frame rate. A
  stream that drops frames shifts offsets. Fixing this means stamping frames with
  capture time or recording with a muxer that preserves timestamps.
- **Look-alike boats.** Sail numbers are the reliable identifier. Visual matching
  of one-design boats is weak by nature.
- **False triggers.** Wave glitter, birds, wakes and passing powerboats move pixels.
  The ROI, `--min-ratio` and `--min-frames` handle most of this, but expect tuning.
  The daily cap bounds the cost of a bad setting.
- **Privacy and credentials.** `.env` is git-ignored. RTSP URLs contain camera
  credentials. Keep them in `.env`, not in shell history or committed files.

## Testing status

| Component | Tested | How |
|---|---|---|
| `score_race.py` | Yes | Synthetic crossings covering all three match methods, a pending boat, a duplicate, two divisions, stacked credits (6%), an ineligible furler and an ignored life jacket. A 6% case was checked by hand. |
| `capture_window.py` | Yes | Synthetic video with a moving box. One clip was written with the expected name. |
| `worker.py`, `firestore_store.py` | Partly | `pytest tests`: 16 tests with an in-memory stand-in for Firestore. They cover the full flow, skip rules, duplicate events, retry limits, permanent errors, concurrent delivery, stale leases and rescoring across clips. The real Firestore calls (`Store` methods), the container build and Eventarc delivery are untested. |
| `admin.py` | No | Needs Firestore. |
| `analyze_finish.py` | No | Needs Vertex or AI Studio credentials and real footage. Compiles, and its error paths run. |

## Possible next steps

0. Run the worker against real Firestore, a real Cloud Run revision and a real
   Eventarc event, and fix what breaks. The `Store` class has never run.
1. Run `analyze_finish.py` on real clips and measure timestamp error against
   hand-timed finishes.
2. Add a golden-file test set: sample `crossings.json` files and expected
   `results.json`.
3. Upload clips to GCS automatically from `capture_window.py`.
4. Stamp frames with capture time to remove the frame-rate assumption.
5. Flag near-ties in scoring when two corrected times differ by less than the
   expected timestamp error.
6. Support class-specific or per-race TCF overrides and a result-publishing step.

## Open questions for the race committee

These are assumptions in the current code. Confirm or change them in `rules.json`.

1. Do the 2% and 4% credits add (6%) or compound (5.92%)? Default is additive.
2. Does the no-spinnaker credit apply only to the Spinnaker division? Default is yes.
3. How close to the finish must the life jacket be waved? The prompt uses within
   about 3 seconds of the bow crossing.
4. Does the furling credit apply to all divisions? Default is yes.
5. Is `furling_credit_eligible` in the roster the right place to record who gets the furling credit? Default is yes.
