# BEERCAM Design

## Goal

Score a sailboat race automatically from finish-line video. The system records
only when boats are likely to be finishing, asks a multimodal model to report each
crossing with a time and identity, and turns those reports into corrected-time
results. Finalized races roll up into series standings, statistics and a public page.
A person stays in the loop for anything uncertain, including who was actually racing.

## Scope

In scope: clip capture, crossing detection, roster matching, time-on-time scoring,
JSON and terminal output.

Out of scope for now: a web UI for results, race start detection, multi-race series scoring,
automatic upload to GCS from the camera machine, rule enforcement (touched marks, OCS), and time-on-distance
scoring (the code is structured to allow it, see below).

## Club rules and context

What the club told us, as the code assumes it. Items marked *unconfirmed* were given from
memory or are my assumption, and are repeated under "Open questions".

| Topic | What we know |
|---|---|
| Summer series | **Friday Night Beercans**. Roughly mid-March to the last Friday in September. Exact dates change every year, so each year's series is entered by hand (`admin.py add-series`). |
| Summer starts | 18:45 for Slow/Small, 18:50 for Fast/Big. Postponements are possible (`admin.py set-start`). |
| Summer cutoff | 22:00. *Unconfirmed, from memory.* |
| Winter series | **Sunday Chowder Series**. One division. Starts 13:00. No racing in rain, in forecast gales, or on days the club hosts the Midwinter series, so a race exists only when something is recorded for the date. |
| Winter cutoff | 17:00. *Unconfirmed, from memory.* |
| Summer divisions | **Slow/Small**: under 29 ft LOA, or PHRF 173 and up. **Fast/Big**: LOA 29 ft or more and PHRF 172 or lower, and all multihulls. A small boat with a fast rating (a Melges 24) is Slow/Small by that wording. *Unconfirmed that this is intended.* |
| Time correction | Time-on-time. TCF = 650 / (550 + PHRF). The formula has not changed in many years but could change between seasons, so its constants are in `rules.json`. |
| Credits | **2% roller furling**, unless the boat has a recessed drum or its PHRF already accounts for the furler (kept in the roster, `furling_credit_eligible`). **4% no spinnaker**, for waving a life jacket while crossing the finish line. Credits are percentages off the TCF. No division is currently ineligible for the no-spinnaker credit, which could change, so eligibility is a setting. *Stacking of the two credits (added, 6%) is my assumption.* |
| Time-on-distance | The club could return to it some day, with credits in seconds per mile instead of percentages. Unlikely. Not implemented, but the scoring code is arranged to allow it. |
| Series winner | Most first-place finishes in a division. Equal counts mean both are winners. No further tie-break has ever been needed. *Fine for now.* |
| Division changes | A boat has never changed division mid-season, but it could. Division is worked out per race. |
| Starts and entries | Starts are honor starts. The person who calls the course and signals the start is often racing, and sometimes does not notice every starter. A list of starters from the course caller is the only definitive record, and sometimes nobody has one. |
| Who was racing | A boat that waves a life jacket was racing. Boats that are not racing do sometimes sail past the finish line. Clues: fenders out, engine running, a boat not rigged, handled, crewed or built to finish with the boats known to be racing, and regulars recognized in the distance. |
| Results page | Public. |

## Architecture

```
camera/RTSP ─> capture_window.py ─> clips/finish_YYYYMMDD_HHMMSS.mp4
                (motion + race window)       │  you copy clips to the bucket
                                             ▼
                      Cloud Storage clips bucket (private, 30-day delete)
                                             │  object finalized (.mp4)
                                          Eventarc
                                             ▼
                       Cloud Run worker (scales to zero) ──> Gemini on Vertex AI
                                             │
                                             ▼
   Firestore: roster, series, races, race_results, finals, clips
        ▲                         │
        │ admin.py                │ admin.py finalize / publish
        │  seed-roster, add-series,▼
        │  parse-entries (voice memo, photo, text), exclude, confirm, dismiss
        │  review (stills from the clips, local page)        public bucket: standings page
```

The command-line tools `analyze_finish.py` and `score_race.py` run the same analysis and
scoring without any cloud services except Gemini, using files in place of Firestore. They
are for testing and for scoring a single clip by hand.

Design rules that hold across both paths:

- Each step can be re-run. A bad Gemini result does not require re-recording, and
  rescoring never calls Gemini.
- Only the Gemini call costs money per use. Everything else is free or nearly free at
  this volume.
- The live result (`race_results`) can change. The published result (`finals`) cannot,
  until a person reopens the race.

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
- **Which craft count.** Only sailboats (monohull or multihull, with a mast and sails)
  can be in the race. The prompt names what to leave out: the committee and mark-set
  boats, powerboats, fishing boats, ferries and spectator boats, jet skis, kayaks, canoes,
  rowing shells, stand up paddleboards, e-foils and other motorized or hydrofoil boards,
  windsurfers, wing foils and kiteboards. A sailboat with its sails down and its engine
  running is still a sailboat. It is reported, and `racing_status` then flags it as a
  possible non-racer. When the model is unsure what a craft is, it is told to leave it
  out. This is a prompt instruction, not a guarantee. A missed craft shows up as a
  `PENDING_ID` row to `dismiss`, and a wrongly skipped racer is missing from the results,
  so spot-check the clips for boats the list lacks. Foiling sailboats are included
  and windsurfers are not, which is my reading of the club's rules. Say if the club
  ever lets sailboards race.
- **Finish line description.** Passed as `--line-description` because the model
  needs to know which line to watch. The default assumes a vertical line at frame
  center.
- **Credit signal.** One extra field feeds scoring: `life_jacket_waved` (boolean),
  plus a short `credit_notes`. The prompt tells the model to attribute a waved life
  jacket to the boat whose crew waves it. Roller furling is deliberately not
  detected from video: jibs are often doused in favor of the spinnaker at the finish,
  so the video would not show the furler when it matters.
- **Output file.** `crossings.json` holds `video`, `model`, `video_start` and the
  sorted `crossings`. It holds no race start. Start times belong to scoring because
  they differ by division.

### score_race.py

**Time model.** Gemini reports time relative to the clip. Start times are wall-clock
times and differ by division, so elapsed time can only be computed once a boat is
matched and its division is known:

```
finish_clock = video_start + crossing_offset_seconds
division     = rules.division_for(series kind, boat)     # from LOA, PHRF, multihull
elapsed      = finish_clock - start[division]
corrected    = elapsed * effective TCF
```

`video_start` comes from the clip file name or `--video-start`. This is why
`capture_window.py` encodes the time in the file name. A finish earlier than the
boat's start is not scored (`finished_before_start`). A finish after the cutoff is a DNF
(`after_cutoff`). Races across midnight are not supported.

**Divisions.** Divisions are derived from the roster, not stored in it, using the
rules in `rules.json` for the series type:

- Summer (`size_rating`): **Fast/Big** if the boat is a multihull, or LOA is at least
  29 ft and PHRF is at most 172. Otherwise **Slow/Small**. So a small boat with a fast
  rating (a Melges 24) is Slow/Small, and a large boat with a slow rating is
  Slow/Small.
- Winter (`single`): one division, `Fleet`.

The division is recorded on each race result, so a boat whose rating changes mid-season
is counted in each division for the races it ran there.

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
  boat's division is allowed by `applies_to_divisions` (default: every division, since no
  division is currently ineligible).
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
`PENDING_ID` with exact finish time, whatever identity Gemini gave, the description,
confidence and flags. Elapsed time is given per division (`elapsed_by_division`) in
the JSON, because the boat's division is unknown until it is identified.

**Duplicates.** Events are processed in finish order. The first match for a roster
boat is its finish. Later matches to the same boat become `PENDING_ID` with a
`duplicate_of:<boat>` flag, since a boat finishes once and a second hit is most
likely a double detection or a misidentification.

**Multiple clips.** `score_race.py` accepts several crossings files and merges them
by finish clock time. Offline it uses the start times and cutoff from `rules.json`
for `--kind`, with `--start` and `--cutoff` to override.

**Output.** One table per division, sorted by corrected time with places, a
`PENDING_ID` table, an after-cutoff table, and `results.json` with `standings` (by
division), `pending_id` and `after_cutoff`. Flags carry low and medium confidence, overlap and visual-match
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
| `roster` | One boat. ID derived from the sail number. LOA, multihull, PHRF, furling eligibility. | `admin.py seed-roster` |
| `series` | One series: kind (`summer`/`winter`), name, start and end dates. Cannot overlap. | `admin.py add-series` |
| `races` | One date (`YYYY-MM-DD`): series, per-division starts, cutoff, entry list, `excluded` and `confirmed` sail numbers, status (`open`/`final`). Created from the series defaults on the first clip or command for the date. | Worker, `admin.py` |
| `race_results` | One crossing. `detected` holds Gemini's raw output. Other fields hold the clip link and the live scoring outcome (`status` of `SCORED`, `PENDING_ID`, `AFTER_CUTOFF`, `NOT_RACING`, `DISMISSED` or `NO_RACE`). `dismissed` is set by a person and survives rescoring. | Worker, and every rescore |
| `finals` | One frozen snapshot per finalized race: every participant, finished or DNF, with division, place and times. | `admin.py finalize` |
| `clips` | One clip: status, attempts, error, lease time | Worker |

`race_results` is the live working copy. All its scoring fields are derived from
`detected`, the roster, the race configuration and the rules, so they can be
recomputed at any time. A manual correction belongs in `detected`, not in the computed
fields. `finals` is the permanent record and is never recomputed.

**Time zones.** Clip names and the start times are both in the recording machine's local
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

### Series, finalizing, standings, stats and the public page

**Races exist on demand.** The club races on specific dates (Fridays in summer, Sundays
in winter), but cancels for rain, gales, and the Midwinter series. Rather than keeping a
schedule, a race document is created when the first clip or admin command for a date
arrives, using the defaults of the series that covers the date. A date with no activity
has no race. A postponement is a change to that race's start times.

**Who was racing.** Starts are honor starts, the person calling the course is often
racing, and sometimes the starters are not all noticed. So there is no dependable
participation list, and boats that are not racing do cross the line. The design does
not pretend otherwise. It collects what evidence exists, lets a person decide, and
records the evidence.

Evidence of participation, strongest first:

1. A start list from the course caller (`set-entries` or `parse-entries`). The only definitive source, and
   the only way to know about boats that started and did not finish.
2. A reviewer's explicit `confirm`.
3. Waving a life jacket at the finish (the no-spinnaker signal). Daysailers do not do it.
4. Crossing the line. Assumed to mean racing unless something says otherwise.

Evidence against:

- Gemini's `racing_status` of `not_racing`, from cues it can see (fenders out, no sails up
  while moving, relaxed crew). Engine noise and boat handling are not visible, and the
  model only sees what the camera sees, so the field is a hint. It never excludes a boat
  by itself. A boat that waves a life jacket is not flagged.
- A reviewer's explicit `exclude`.

Policy:

- A flagged `possible_non_racer` must be resolved with `confirm` or `exclude` before the
  race can be finalized. That puts a person's eyes on exactly the boats the video doubted.
- `exclude` is per boat per race. The boat is left out of results, DNFs and statistics.
  It overrides the start list. The crossing stays in `race_results` as `NOT_RACING`.
- `add-finish` adds a boat the video missed, with a finish time and an optional
  no-spinnaker credit. It writes an ordinary `race_results` document (the "clip" starts at
  the finish and the offset is zero, `clip_uri` is `manual:...`, `manual: true`), so
  scoring, credits, review, cutoff and finalizing all treat it like a detected finish.
  Its flag is `added_by_hand` and its recorded evidence includes `added_by_hand`. It is
  not tied to a clip, so reprocessing never removes it. It is removed with `dismiss`. A
  second crossing for the same boat is set aside as a duplicate by the normal rule, and
  the command warns and names the earlier crossing to dismiss. The boat must be in the
  roster. The time is trusted as given, so a time before the boat's start is held out as
  `finished_before_start` like any other.
- `dismiss` is per crossing, for unidentified boats (a daysailer not in the roster). It
  stays in `race_results` as `DISMISSED`.
- Each finalized row records its `evidence` (`finish`, `entry_list`, `life_jacket`,
  `confirmed_by_reviewer`, `added_by_hand`), so a result that rests on `finish` alone can be told from
  one with corroboration.

What this cannot fix: a boat that started and retired, with no start list, is invisible
and is never counted as a DNF. A non-racer the model cannot see cues for is scored.
Statistics for entered, DNF and finish rate are therefore best-effort, and the public
page says whether each race had a recorded start list.

**Finalizing.** `finalize` rescores, then writes one snapshot to `finals` containing
every participant. It refuses to run while finishers are unidentified (unless
`--drop-pending`), boats are flagged as possible non-racers and unreviewed, or the
entry list is missing (unless `--no-entries`). Statistics
read only `finals`, so later changes to the roster, the rules or `race_results` do not
rewrite history. `reopen` deletes the snapshot.

**Standings.** Per division, rank by number of first places. Boats with equal firsts
share the rank (both winners, as the club prefers). Within a shared rank, boats are
listed by seconds, then thirds, then name, which affects only the order on screen.
A race with a single finisher counts as a first for that boat.

**Statistics** (`series_stats.py`, pure functions of the finals):

- Per boat and division (a boat is "entered" if it was on the start list or finished, and
  was not excluded): entered, finished, DNF, finish rate, firsts, seconds,
  thirds, podiums, best place, average place, average percent behind the winner's
  corrected time, races using the no-spinnaker credit, races using the furling
  credit, longest streak of consecutive races entered.
- Per series: races held, total entries, average boats per race, different boats,
  largest fleet, closest finish (smallest corrected-time gap between first and second),
  most wins.

**Public page.** `standings_page.py` renders static HTML: an index of series and one
page per series (standings, statistics, every race's results). `admin.py publish`
uploads it to a separate public bucket (`<project>-beercam-site`), readable by anyone
who has the URL but not listable. It is separate from the private clips bucket, which
keeps public access prevention enforced. The page shows boat names, sail numbers and
results, and never the clip links. All text is HTML-escaped. Pages are regenerated in
full on each publish, and nothing runs when no one publishes, so the page costs
nothing at rest.

**Why static HTML.** No always-on server, no new access control, and nothing to
break in the middle of a race. The cost is that the page updates only when you
publish (or finalize with `--publish`), which suits results that are final only after
a person has reviewed them.

### start_list.py: reading the course caller

The course caller is often racing and has no time for a form, so the intake accepts
whatever they can produce: a voice memo, a photo of a sheet, or a text message. Gemini 2.5
Flash reads audio and images directly (m4a, mp3, wav, ogg, flac, aac and webm audio, and
jpeg, png and webp images). Voice memos are small, so they are sent inline.

Gemini only extracts. It returns one `Mention` per boat (`as_heard`, name, sail number,
confidence) and `other_notes` for everything else said (retirements, boats that did not
start, postponements). Matching to the roster is ordinary code, so a misheard name cannot
silently become the wrong boat:

- Sail number first, then boat name, as in the video scorer.
- A name within `difflib` ratio 0.8 of exactly one roster name is accepted and labelled
  `fuzzy_name`. A name close to two boats is not guessed.
- A name and number pointing to different boats, a boat not in the roster, and a mention
  with neither name nor number are returned as "needs a person". They are never saved.
- A boat said twice is listed once.

The prompt includes the roster for spelling only, with an instruction to write what was
heard when nothing on the list fits. Nothing is saved until the operator confirms. The
saved race records `entries_source` (kind, file name, time, counts, notes) for audit.
Retirements the speaker mentions are kept as notes, not applied: a boat that started
and retired is a starter, so it stays on the list and becomes a DNF.

Limits: a sail number spoken as words that the model fails to convert to digits will not
match, and shows up under "needs a person". Accuracy on real, wind-and-wake voice memos is
untested. Getting the memo to the operator is outside the system.

### review_frames.py: stills for the reviewer

`admin.py review` rescored the day, picks the crossings that need a person (unidentified,
or carrying `possible_non_racer`, `visual_match_verify`, `overlap`, `low_confidence`,
`credit:no_spinnaker`, `duplicate_of`, `finished_before_start` or `after_cutoff`), and
writes `review/DATE/index.html`. Each item has three stills (3 s before, at the line, 2 s
after the crossing time Gemini reported), what Gemini saw, and the exact `exclude`,
`confirm` or `dismiss` command. Clips come from `clips/` if present and otherwise from the
bucket. The page contains stills from private clips, so it is written locally,
git-ignored, and never published.

### beercam_common.py

Time helpers with no heavy imports, so `score_race.py` runs without the Gen AI
SDK or OpenCV installed (it still needs the standard library only).

## Infrastructure decisions (terraform/)

Details are in `terraform/README.md`. The choices that matter:

- **Serverless, scale to zero.** Cloud Run with `min_instance_count = 0` and a maximum of
  3, so nothing costs money between races. Firestore uses the free `(default)` database.
- **Least privilege.** The worker's account (`beercam-worker`) has `storage.objectViewer`
  on the clips bucket only (not project-wide), plus `aiplatform.user` and `datastore.user`.
  A second account (`beercam-trigger`) holds the Eventarc permissions, so the worker does not.
  The service is not publicly callable.
- **Private clips, public page.** The clips bucket enforces public access prevention. The
  standings page lives in a separate bucket that anyone can read by URL but not list.
- **Cost guard rails.** Clips are deleted after 30 days. An optional $10 monthly budget
  alerts at 50% and 100%. A budget does not stop spending. The motion gate and the
  200-clips-per-day cap limit Gemini calls.
- **Eventarc cannot filter by file name.** Direct Cloud Storage events filter on type and
  bucket only, so the worker skips anything that is not an `.mp4`.
- **Vertex AI in `us-central1`**, separate from the `us-east1` default for everything
  else, because model availability varies by region. Check before moving it.
- **Enabled APIs.** Run, Vertex AI, Storage, Firestore, Eventarc, Cloud Build and Artifact
  Registry, plus Pub/Sub, Resource Manager and IAM as dependencies.
- **Image deployed outside Terraform.** The service starts on a placeholder image. Deploys
  with `gcloud run deploy --source .` are not reverted by `terraform apply`.
- **Teardown is easy.** Deletion protection is off for Cloud Run and Firestore by default
  (variables turn it on). APIs stay enabled on destroy.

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
| Divisions computed from LOA, PHRF and multihull | The club defines them by those rules, and ratings change. | The roster must carry accurate LOA and multihull data. |
| Start time per division, race created on demand | Summer divisions start 5 minutes apart, races are postponed or cancelled, and there is no schedule to maintain. | Elapsed time is unknown for an unidentified boat until it is matched. |
| Frozen `finals` snapshots | Published results must not change when the roster or rules are edited later. | A correction means `reopen` then `finalize`. |
| Participation decided by a person, with video hints | Starts are honor starts, so no list is dependable, and non-racers do cross the line. | A reviewer must look at flagged boats. DNFs are undercounted without a list. |
| Static public page in its own bucket | Cheap, no server, keeps clips private. | Updates only when published. Results are world-readable. |
| MIT license | Simple and permissive. Apache-2.0 was considered for its patent grant. Neither can be revoked for copies already released. Relicensing later is possible for code you wrote alone, and needs contributors' agreement (or a CLA) for theirs. | None significant. |
| Real roster not committed (`roster.csv` ignored), sample committed (`roster.example.csv`) | The fleet's real boats and ratings stay out of a public repository, and the tests do not depend on them. | A fresh clone needs `cp roster.example.csv roster.csv`. The real fleet also lives in Firestore. |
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
| `score_race.py` | Yes | Synthetic crossings covering all three match methods, a pending boat, a duplicate, divisions with separate starts, stacked credits (6%), cutoff and before-start handling. A 6% case was checked by hand. |
| `capture_window.py` | Yes | Synthetic video with a moving box. One clip was written with the expected name. |
| `worker.py`, `firestore_store.py`, `series_stats.py`, `standings_page.py` | Partly | `pytest tests`: 74 tests with an in-memory stand-in for Firestore. They cover the full flow, skip rules, duplicate events, retry limits, permanent errors, stale leases, division boundaries (29 ft, PHRF 172/173, multihulls, winter), per-division starts, postponement, cutoff, finalizing with DNFs, entry-list handling, non-racer hints, exclusion, confirmation and dismissal, recorded evidence, reading start lists (fuzzy and ambiguous matches, unsupported files, a stand-in for Gemini, the exclusion list in the video prompt), boats added by hand, frame extraction and the review page, series overlap, standings ranking and ties, boat and series statistics, and page rendering including HTML escaping. The real Firestore calls (`Store` methods), the container build, Eventarc delivery and the public bucket are untested. |
| `admin.py` | No | Needs Firestore. It compiles and its argument parser runs. |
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
6. Per-race TCF overrides.
7. A way for the course caller to submit the start list themselves (a form or a file
   dropped in a bucket) instead of someone running `set-entries`.
7a. A private upload link so the course caller can send the memo straight into the
   system. It would need access control, because anything that accepts uploads and calls
   Gemini can be abused.
7b. Check `parse-entries` against real voice memos recorded on the water.
8. Serialize rescoring per date to remove the stale-row race.
9. Tie-breakers beyond a shared rank, and series scoring options other than most
   firsts, if the club ever wants them.

## Open questions for the race committee

These are assumptions in the current code. Most can be changed in `rules.json`.

1. Do the 2% and 4% credits add (6%) or compound (5.92%)? Default is additive.
2. How close to the finish must the life jacket be waved? The prompt uses within
   about 3 seconds of the bow crossing.
2a. Is it intended that a small boat with a fast rating (under 29 ft, PHRF 172 or lower,
   such as a Melges 24) races in Slow/Small? That is how the division wording reads.
3. Are the cutoffs right? The values in `rules.json` (22:00 summer, 17:00 winter) came
   from memory. Fine for now, confirm when convenient.
4. Does the furling credit apply to all divisions? Default is yes.
5. How does the course caller's message reach whoever runs `admin.py`? A voice memo,
   photo or text works as input now, but someone must forward it. Without any message,
   boats that started and retired are never counted, and `--no-entries` is how the race
   is finalized.
6. Boats with equal first-place counts share the rank. This was fine for now. Revisit
   if it ever matters for series prizes.
7. Is a boat that finishes after the cutoff always a DNF, or does the committee
   sometimes extend the cutoff for a race? (`set-cutoff` handles the latter.)
