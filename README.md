# B.E.E.R.C.A.M.

**Bullshit Esoteric Electronic Race Committee Automation Machine**

Automated sailboat finish-line scoring. A fixed camera watches the finish line.
Motion detection saves short clips. Gemini (via the Google Gen AI SDK) reads each
clip and lists every boat that crossed, with the time. A scoring script matches
boats to the fleet roster and produces time-on-time corrected standings.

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
`race_results` collection in Firestore, and rescores the whole race day against the
`roster` and `races` collections. Then:

```bash
python admin.py seed-roster roster.csv
python admin.py set-race-start 18:30:00
python admin.py standings
```

## Files

| File | Purpose |
|---|---|
| `capture_window.py` | Records a 15 s clip only when motion occurs in the finish-line ROI during the race window. |
| `analyze_finish.py` | Sends a video (local path or `gs://` URI) to Gemini and writes crossing events as JSON. |
| `score_race.py` | Matches crossings to the roster, applies TCF, prints standings, writes `results.json`. |
| `worker.py`, `Dockerfile` | Cloud Run worker: reacts to a new clip in the bucket, analyzes it, stores and rescores in Firestore. |
| `firestore_store.py` | Firestore reads and writes, and the day-level rescoring. |
| `admin.py` | Load the roster, set the race start, print standings, reprocess a clip. |
| `beercam_common.py` | Shared time parsing and formatting helpers. |
| `scoring_rules.py` | TCF formula, credits and corrected-time math, driven by `rules.json`. |
| `rules.json` | Season rules: TCF formula, credit percentages, stacking. Edit this each season. |
| `roster.example.csv` | Sample fleet: 6 boats, 2 divisions, with PHRF ratings. Copy to `roster.csv` (git-ignored) and edit. |
| `.env.example` | Configuration template. |

## Deploying

First time on Google Cloud? Follow [docs/DEPLOY.md](docs/DEPLOY.md).

## Infrastructure

`terraform/` provisions the Google Cloud side (clips bucket, Firestore, Cloud Run worker,
Eventarc trigger, optional budget). See [terraform/README.md](terraform/README.md).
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
python analyze_finish.py clips/finish_20250614_183512.mp4 --race-start 18:30:00
python analyze_finish.py gs://bucket/finish.mp4 --race-start 18:30:00 --video-start 18:35:12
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

### 3. Score the race (`score_race.py`)

```bash
python score_race.py crossings.json --roster roster.csv --rules rules.json --out results.json
python score_race.py crossings_*.json          # several clips from one race
```

Output is a table per division, a `PENDING_ID` table, and `results.json`.

## Scoring rules

Season rules live in `rules.json`. The code does not hard-code them.

- `base TCF = 650 / (550 + PHRF)` (the numerator and offset are in `rules.json`)
- `elapsed_seconds = (video_start + crossing_offset_seconds) - race_start`
- `effective TCF = base TCF * (1 - credit%/100)`
- `corrected_seconds = elapsed_seconds * effective TCF` (a higher TCF is a faster boat)
- Standings sort by corrected time within each division.

### Credits

Credits are percentages off the TCF, so they shorten corrected time.

| Credit | Default | Awarded when |
|---|---|---|
| `roller_furling` | 2% | The roster has `furling_credit_eligible = yes`. Not detected from video, because jibs are often doused for the spinnaker at the finish. |
| `no_spinnaker` | 4% | Video shows a life jacket being waved at the finish **and** the boat's division is in `applies_to_divisions` (default: `Spinnaker` only). |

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
finish time and elapsed time so a person can assign them. A second detection of an
already-matched boat also becomes `PENDING_ID`, flagged `duplicate_of:<boat>`.

### Flags

| Flag | Meaning |
|---|---|
| `low_confidence`, `medium_confidence` | Gemini was unsure of the time or identity. |
| `overlap` | Another boat blocked the view or finished within 1 second. |
| `visual_match_verify` | Matched by color only. Check before posting. |
| `duplicate_of:<boat>` | Probable double detection. |

## Roster format

`roster.csv` (your real fleet, git-ignored; start from `roster.example.csv`) columns: `boat_name, sail_number, hull_color, sail_color, division, phrf, furling_credit_eligible`.
TCF is computed from `phrf` using `rules.json`, so there is no `tcf` column.
`furling_credit_eligible` must be `yes` or `no`. Use plain single-word colors (`navy`, `red`, `white`) so description matching works.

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
