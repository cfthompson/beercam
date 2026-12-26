# B.E.E.R.C.A.M.

**Bullshit Esoteric Electronic Race Committee Automation Machine**

Automated sailboat finish-line scoring. A fixed camera watches the finish line.
Motion detection saves short clips. Gemini (via the Google Gen AI SDK) reads each
clip and lists every boat that crossed, with the time. A scoring script matches
boats to the fleet roster and produces time-on-time corrected results. Finalized races
roll up into series standings, statistics and a public web page.

See [docs/DESIGN.md](docs/DESIGN.md) for architecture and design decisions.

## Pipeline

```
camera/RTSP ──> capture_window.py ──> clips/finish_YYYYMMDD_HHMMSS.mp4
                (motion + race window)            │
                                                  ▼
                              analyze_finish.py (Gemini 2.5 Flash)
                                                  │
                                           crossings.json
                                                  │
                         roster.csv ──> score_race.py ──> terminal table + results.json
```

## Cloud flow

Upload a clip named `finish_YYYYMMDD_HHMMSS.mp4` to the bucket. Eventarc calls the
worker. The worker analyzes the clip with Gemini, writes each crossing to the
`race_results` collection in Firestore, and rescores the whole race day. The race
committee's start list and your review turn that live result into a final one:

```bash
python admin.py parse-entries memo.m4a                  # read the course caller's voice memo
python admin.py review                                  # page of stills for crossings to check
python admin.py add-finish "USA 1274" 19:01:13 --no-spinnaker   # a boat the video missed
python admin.py exclude "USA 5518"                      # was not racing (fenders out)
python admin.py standings                               # live result, rescored on demand
python admin.py finalize --publish                      # freeze the race, update the web page
python admin.py series-standings 2025-summer            # series standings and stats
```

Once a year: `python admin.py seed-roster`, then
`python admin.py add-series 2025-summer --kind summer --start 2025-03-14 --end 2025-09-26`.

## Series, divisions and standings

- **Series.** `summer` (Friday Night Beercans) and `winter` (Sunday Chowder Series). You
  add each year's series with its dates. A race exists only for dates that have clips or
  commands, so rained-out days and Midwinter days need no handling.
- **Divisions.** Worked out from the roster, never typed in. Summer has two. A boat is
  **Fast/Big** if it is a multihull, or its LOA is 29 ft or more and its PHRF is 172 or
  lower. Every other boat is **Slow/Small**. Winter has one division, `Fleet`. The
  thresholds are in `rules.json`. A boat's division is recorded per race, so a boat that
  changes division mid-season appears in both.
- **Start list.** The course caller can report the starters in whatever form is easy:
  a voice memo, a photo of a sign-in sheet, or a text message. `admin.py parse-entries`
  sends it to Gemini, which lists the boats it heard (and notes retirements and other
  remarks). Code then matches them to the roster. Close spellings are accepted and
  labelled. Anything not found, or ambiguous, is shown for you and is never guessed.
  Nothing is saved until you confirm. Audio can be m4a, mp3, wav, ogg, flac, aac or
  webm. Photos can be jpg, png or webp (convert iPhone HEIC photos first). Sending the
  memo to whoever runs `admin.py` is still up to you (text message, email).
- **Review page.** `admin.py review` builds a local page with three stills per crossing
  that needs a look (3 s before, at the line, 2 s after): boats flagged as possible
  non-racers, unidentified boats, life-jacket credits, overlaps and low confidence. Each
  item shows what Gemini saw and the command to confirm, exclude or dismiss it. The page
  holds stills from private clips, so it stays on your machine.
- **Starts and cutoff.** Defaults come from `rules.json`: summer 18:45 Slow/Small and
  18:50 Fast/Big, cutoff 22:00. Winter 13:00, cutoff 17:00. Change one race with
  `admin.py set-start` and `set-cutoff` (a postponement).
- **Who was racing.** Starts are on the honor system, so there is no reliable list.
  The system uses what evidence there is and lets a person decide:
  - Any boat that crosses the line is scored by default.
  - Gemini flags boats that look like they are not racing (`possible_non_racer`). A boat
    waving a life jacket is never flagged. You must `confirm` or `exclude` each flagged
    boat before a race can be finalized.
  - `admin.py add-finish "USA 1274" 19:01:13` adds a boat the video missed.
  - `admin.py exclude "USA 1274"` leaves a boat out of a race entirely (it was
    daysailing). `dismiss EVENT_ID` drops an unidentified crossing.
  - If the course caller reports who started, record it. It is the only way to know
    about boats that started and did not finish. Boats on the list with no finish are
    DNF, as is a boat finishing after the cutoff. See "Start list" below.
  - Without a list, boats that started but did not finish are simply unknown, so the
    DNF and finish-rate statistics undercount. The public page says when a race has no
    recorded list.
- **Finalizing.** `admin.py finalize` freezes a race as a snapshot once nothing is left
  as `PENDING_ID`. Standings and statistics use only finalized races, so later roster
  edits cannot change past results. `admin.py reopen` undoes it.
- **Standings.** Per division, ranked by number of first-place finishes. Boats with the
  same number of firsts share a rank (both are winners).
- **Statistics.** Per boat: races entered, finished and DNF, finish rate, firsts,
  seconds, thirds, best and average place, average percent behind the winner, how often
  the no-spinnaker credit was used, and longest streak of consecutive races. Per
  series: races held, boats per race, different boats, closest finish, largest fleet,
  most wins.
- **Public page.** `admin.py publish` writes static HTML to a public bucket
  (`terraform output site_url`). It shows boat names, sail numbers and results to
  anyone. `--publish` on `finalize` does it automatically.

## Files

| File | Purpose |
|---|---|
| `capture_window.py` | Records a 15 s clip only when motion occurs in the finish-line ROI during the race window. |
| `analyze_finish.py` | Sends a video (local path or `gs://` URI) to Gemini and writes crossing events as JSON. |
| `score_race.py` | Matches crossings to the roster, computes divisions, elapsed and corrected times, prints results, writes `results.json`. |
| `worker.py`, `Dockerfile` | Cloud Run worker: reacts to a new clip in the bucket, analyzes it, stores and rescores in Firestore. |
| `firestore_store.py` | Firestore reads and writes, race creation, day-level rescoring and finalizing. |
| `series_stats.py` | Series standings and statistics from finalized races. |
| `standings_page.py` | Renders the public HTML pages. |
| `start_list.py` | Reads a voice memo, photo or text listing the starters, and matches it to the roster. |
| `review_frames.py` | Extracts stills from clips and builds the local review page. |
| `admin.py` | Roster, series, race details, entries, finalize, series standings, publish, reprocess a clip. |
| `beercam_common.py` | Shared time parsing and formatting helpers. |
| `scoring_rules.py` | TCF formula, credits and corrected-time math, driven by `rules.json`. |
| `rules.json` | Season rules: TCF formula, credits, stacking, divisions, start times, cutoff. Edit when rules change. |
| `roster.example.csv` | Sample fleet of 7 boats with LOA, PHRF and multihull flag. Copy to `roster.csv` (git-ignored) and edit. |
| `.env.example` | Configuration template. |

## Deploying

First time on Google Cloud? Follow [docs/DEPLOY.md](docs/DEPLOY.md).

## Infrastructure

`terraform/` provisions the Google Cloud side (clips bucket, public page bucket, Firestore,
Cloud Run worker, Eventarc trigger, optional budget). See [terraform/README.md](terraform/README.md).
The worker (`worker.py`, `Dockerfile`) ties the scripts to the trigger. See below.

## Setup

Requires Python 3.11+.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                  # then edit
cp roster.example.csv roster.csv      # then list your real boats
```

### Gemini backend

Pick one in `.env`.

**Vertex AI (production).** Uses Application Default Credentials.
```bash
gcloud auth application-default login
```
```
GOOGLE_GENAI_USE_VERTEXAI=true
GOOGLE_CLOUD_PROJECT=your-project
GOOGLE_CLOUD_LOCATION=us-central1
```

**Google AI Studio (local testing).**
```
GOOGLE_GENAI_USE_VERTEXAI=false
GEMINI_API_KEY=...
```
`gs://` URIs are not supported on this backend. Local files are uploaded through
the Files API and deleted after the call.

## Usage

### 1. Capture clips (`capture_window.py`)

```bash
python capture_window.py --source rtsp://user:pass@cam/stream1 --window 18:00-20:30
python capture_window.py --source test.mp4 --ignore-window      # offline test
```

Outside the window the stream is not opened. Inside it, a clip is saved when the
fraction of changed pixels in the ROI stays above `--min-ratio` for
`--min-frames` consecutive frames. Each clip includes a short pre-roll.

Key options (each also has an environment variable, see `.env.example`):

| Option | Default | Meaning |
|---|---|---|
| `--roi-x MIN MAX` | `0.48 0.52` | Horizontal extent of the ROI, as fractions of frame width. |
| `--roi-y MIN MAX` | `0.0 1.0` | Vertical extent, as fractions of frame height. |
| `--min-ratio` | `0.02` | Fraction of ROI pixels that must change. |
| `--clip-seconds` | `15` | Clip length, including pre-roll. |
| `--pre-roll` | `2` | Seconds of video kept from before the trigger. |
| `--max-clips-per-day` | `200` | Cost cap. |
| `--fourcc` | `mp4v` | Codec. Use `avc1` for H.264 if your OpenCV build has it. |

Tune the ROI and `--min-ratio` against real footage before race day. Wave glitter
and glare are the usual sources of false triggers.

### 2. Analyze a clip (`analyze_finish.py`)

```bash
python analyze_finish.py clips/finish_20250614_183512.mp4
python analyze_finish.py gs://bucket/finish.mp4 --video-start 18:35:12
```

`--video-start` is the wall-clock time of the video's first frame. It is read from
the file name for clips made by `capture_window.py`. For any other file, pass it.

Other options: `--line-description` (where the finish line is in the picture),
`--model` (default `gemini-2.5-flash`), `--fps` (default 4), `--out`
(default `crossings.json`).

Each crossing in the output has:

| Field | Meaning |
|---|---|
| `crossing_offset_seconds` | Seconds from the start of the video when the bow crosses the line. |
| `sail_number` | As legible, or `null`. |
| `boat_name` | As legible, or `null`. |
| `visual_description` | Hull color, sail colors, boat type, notes such as "silhouetted". |
| `confidence` | `high`, `medium` or `low`. |
| `overlap_warning` | `true` if another boat blocked the view or crossed within 1 second. |
| `life_jacket_waved` | `true` if a crew member waves a life jacket within about 3 seconds of the crossing. |
| `credit_notes` | One sentence on what the model saw for `life_jacket_waved`. |
| `racing_status` | `racing`, `not_racing` or `unclear`: does the boat look like it is racing (fenders out, no sails up, and so on)? A hint for a reviewer, never an automatic exclusion. |
| `racing_notes` | One sentence naming the cues behind `racing_status`. |

### 3. Score the race (`score_race.py`)

```bash
python score_race.py crossings.json --roster roster.csv --rules rules.json --out results.json
python score_race.py crossings_*.json          # several clips from one race
python score_race.py crossings.json --kind winter
python score_race.py crossings.json --start Fast/Big=19:05:00 --cutoff 21:30:00
```

This offline scorer uses the start times and cutoff from `rules.json` for the series
type (`--kind`, default `summer`). Output is a table per division, a `PENDING_ID`
table, an after-cutoff table, and `results.json`. It does not need Firestore.

## Scoring rules

Season rules live in `rules.json`. The code does not hard-code them.

- `base TCF = 650 / (550 + PHRF)` (the numerator and offset are in `rules.json`)
- `finish time = video_start + crossing_offset_seconds`, and `elapsed = finish time - the start time of the boat's division`
- `effective TCF = base TCF * (1 - credit%/100)`
- `corrected_seconds = elapsed_seconds * effective TCF` (a higher TCF is a faster boat)
- Standings sort by corrected time within each division.

### Credits

Credits are percentages off the TCF, so they shorten corrected time.

| Credit | Default | Awarded when |
|---|---|---|
| `roller_furling` | 2% | The roster has `furling_credit_eligible = yes`. Not detected from video, because jibs are often doused for the spinnaker at the finish. |
| `no_spinnaker` | 4% | Video shows a life jacket being waved at the finish **and** the boat's division is in `applies_to_divisions` (default: every division). |

Set `furling_credit_eligible` to `yes` only for boats that have a roller-furling
jib and no exemption. Use `no` for boats without a furler, with a recessed drum, or
whose PHRF rating already accounts for the furler.

Two credits on one boat add by default (2% + 4% = 6%). Set `credit_stacking` to
`multiplicative` in `rules.json` to compound them instead.

The video-detected credit (`no_spinnaker`) adds a `credit:no_spinnaker` flag so a
person can verify it against the footage before results are posted. The furling
credit comes from the roster and is not flagged. Another credit flag:

| Flag | Meaning |
|---|---|
| `life_jacket_ignored_division` | Life jacket waved in a division that gets no such credit. |

A boat in `PENDING_ID` shows a life-jacket signal (`NS`) if the model saw one. It is
applied only once the boat is identified.

To fix a wrong credit or ID, edit the field in `crossings.json` (for example
`life_jacket_waved`, `sail_number`) and run `score_race.py` again.

### Matching order

1. **Sail number.** Normalized, so `USA 1274`, `usa-1274` and `1274` are equal.
2. **Boat name.** Case and punctuation ignored.
3. **Visual description.** Only if the description names both the roster boat's hull
   color and sail color and exactly one roster boat fits. Flagged
   `visual_match_verify`.

Unmatched boats are not dropped. They appear as `PENDING_ID` rows with their exact
finish time so a person can assign them. Elapsed time is not shown for them because it
depends on the division's start. A second detection of an
already-matched boat also becomes `PENDING_ID`, flagged `duplicate_of:<boat>`.

### Flags

| Flag | Meaning |
|---|---|
| `low_confidence`, `medium_confidence` | Gemini was unsure of the time or identity. |
| `overlap` | Another boat blocked the view or finished within 1 second. |
| `visual_match_verify` | Matched by color only. Check before posting. |
| `duplicate_of:<boat>` | Probable double detection. |
| `finished_before_start:<boat>` | The crossing is earlier than the boat's division start. Not scored. |
| `after_cutoff` | Finished after the cutoff. Counted as DNF. |
| `possible_non_racer` | The video suggests the boat was not racing. Must be confirmed or excluded before finalizing. |
| `confirmed_racing` | A reviewer confirmed the boat was racing. |
| `excluded_not_racing` | A reviewer excluded the boat. It is not scored. |
| `added_by_hand` | The finish was entered with `add-finish`, not read from video. |
| `finished_but_not_on_entry_list` | A start list exists and the boat is not on it. |

## Roster format

`roster.csv` is your real fleet and is git-ignored. Start from `roster.example.csv`.
Columns: `boat_name, sail_number, hull_color, sail_color, loa_ft, multihull, phrf, furling_credit_eligible`.

- There is no `division` column. It is computed from `loa_ft`, `multihull` and `phrf`.
- There is no `tcf` column. TCF is computed from `phrf` using `rules.json`.
- `multihull` and `furling_credit_eligible` must be `yes` or `no`.
- Use plain single-word colors (`navy`, `red`, `white`) so description matching works.
- Guests and visitors need a roster row too, or their finish stays `PENDING_ID`.

## Known limits

- Gemini's timestamps are approximate. Validate against known footage before using
  results for close finishes.
- Clip length assumes the camera delivers its nominal frame rate. Dropped frames
  make clip offsets drift.
- Vertex AI inline uploads are limited to about 18 MB here. Larger local files must
  be copied to GCS first (`gcloud storage cp`).
- Pre-roll frames live in memory, about 6 MB each at 1080p.
- Nothing has been run against live Gemini, Firestore or Cloud Run yet. `score_race.py`
  and `capture_window.py` were run with synthetic data, and the worker logic
  (`pytest tests`) with an in-memory stand-in for Firestore.

## License

MIT. See [LICENSE](LICENSE).
