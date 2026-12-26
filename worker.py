"""BEERCAM Cloud Run worker.

Eventarc posts a CloudEvent here whenever an object is finalized in the clips bucket.
For each new .mp4 the worker asks Gemini for the finish-line crossings, stores them in
Firestore, and rescores the whole race day.

Retry policy matters because Gemini costs money and Eventarc retries any non-2xx reply
for hours:
  * Not a finalized .mp4, wrong bucket, or a name we cannot read a start time from:
    log and reply 200. Retrying cannot help.
  * Already done, failed, or being processed: skip. (busy replies 503 so the event is
    redelivered later, after the first delivery has finished.)
  * Permanent API error (400, 403, 404): mark the clip failed, reply 200.
  * Anything else: reply 500 and let Eventarc retry, up to MAX_ATTEMPTS in total.

Environment: CLIPS_BUCKET, GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION, GEMINI_MODEL,
and optionally ANALYZE_FPS, FINISH_LINE_DESCRIPTION, MAX_ATTEMPTS, RULES_PATH.
"""

from __future__ import annotations

import logging
import os

from flask import Flask, request
from google.genai import errors as genai_errors

from analyze_finish import (
    DEFAULT_LINE_DESCRIPTION,
    DEFAULT_MODEL,
    AnalysisError,
    analyze_video,
    make_client,
)
from beercam_common import clock_from_clip_name, date_from_clip_name
from firestore_store import Store, build_crossing_docs, clip_id_for, rescore_day
from scoring_rules import load_rules

FINALIZED = "google.cloud.storage.object.v1.finalized"
PERMANENT_API_CODES = {400, 403, 404}

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("beercam.worker")

app = Flask(__name__)
RULES = load_rules(os.getenv("RULES_PATH", "rules.json"))

_store: Store | None = None
_client = None


def get_store() -> Store:
    global _store
    if _store is None:
        _store = Store()
    return _store


def run_analysis(uri: str) -> list[dict]:
    global _client
    if _client is None:
        _client = make_client()
    client, is_vertex = _client
    return analyze_video(
        client,
        is_vertex,
        uri,
        model=os.getenv("GEMINI_MODEL", DEFAULT_MODEL),
        fps=float(os.getenv("ANALYZE_FPS", "4")),
        line_description=os.getenv("FINISH_LINE_DESCRIPTION") or DEFAULT_LINE_DESCRIPTION,
    )


def process_clip(bucket: str, name: str) -> tuple[str, int]:
    """Handle one finalized object. Returns (message, HTTP status)."""
    expected_bucket = os.getenv("CLIPS_BUCKET")
    if expected_bucket and bucket != expected_bucket:
        return f"skipped: bucket {bucket} is not {expected_bucket}", 200
    if not name.lower().endswith(".mp4"):
        return f"skipped: {name} is not an .mp4", 200

    race_date = date_from_clip_name(name)
    video_start = clock_from_clip_name(name)
    if not race_date or not video_start:
        log.error("cannot read a start time from %s (expected finish_YYYYMMDD_HHMMSS.mp4)", name)
        return f"skipped: {name} has no timestamp in its name", 200

    uri = f"gs://{bucket}/{name}"
    clip_id = clip_id_for(name)
    max_attempts = int(os.getenv("MAX_ATTEMPTS", "3"))
    store = get_store()

    verdict, attempts = store.claim_clip(clip_id, uri, max_attempts=max_attempts)
    if verdict == "busy":
        return f"{name} is already being processed", 503
    if verdict in {"done", "failed"}:
        return f"skipped: {name} already {verdict}", 200

    try:
        log.info("analyzing %s (attempt %d of %d)", uri, attempts, max_attempts)
        crossings = run_analysis(uri)
        docs = build_crossing_docs(
            race_date, clip_id, uri, video_start, crossings,
            os.getenv("GEMINI_MODEL", DEFAULT_MODEL),
        )
        store.replace_crossings(uri, docs)
        rescore_day(store, race_date, RULES)
        store.finish_clip(clip_id, "done", crossings=len(crossings))
        log.info("%s: %d crossing(s) stored", name, len(crossings))
        return f"{name}: {len(crossings)} crossing(s)", 200
    except Exception as e:  # noqa: BLE001 - classify everything below
        permanent = (
            isinstance(e, genai_errors.APIError) and e.code in PERMANENT_API_CODES
        ) or (isinstance(e, AnalysisError) and not str(e).startswith("Unparseable"))
        log.exception("failed to process %s", uri)
        if permanent or attempts >= max_attempts:
            store.finish_clip(clip_id, "failed", error=str(e)[:500])
            return f"{name} failed permanently: {e}", 200
        store.finish_clip(clip_id, "retry", error=str(e)[:500])
        return f"{name} failed, will retry: {e}", 500


@app.get("/")
def health():
    return "BEERCAM worker ok", 200


@app.post("/")
def on_event():
    event_type = request.headers.get("ce-type", "")
    if event_type != FINALIZED:
        return f"skipped: event type {event_type or '(none)'}", 200
    body = request.get_json(silent=True) or {}
    bucket, name = body.get("bucket"), body.get("name")
    if not bucket or not name:
        log.error("event has no bucket/name: %s", body)
        return "skipped: malformed event", 200
    message, status = process_clip(bucket, name)
    return message, status
