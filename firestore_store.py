"""Firestore persistence for BEERCAM, plus the day-level rescoring that uses it.

Collections (all in the project's (default) database):

  roster        one doc per boat: boat_name, sail_number, hull_color, sail_color,
                division, phrf, furling_credit_eligible
  races         one doc per race date (id YYYY-MM-DD): race_start "HH:MM:SS"
  race_results  one doc per detected crossing. `detected` holds what Gemini reported.
                Top-level fields hold the clip link and the scoring outcome.
  clips         processing ledger, one doc per clip: status, attempts, error.
                Stops Eventarc retries and duplicate events from re-running Gemini.

`Store` is a thin wrapper over Firestore. `rescore_day` holds the logic and only
calls Store methods, so it can be tested with an in-memory stand-in.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any

from beercam_common import format_clock, parse_clock
from score_race import build_event, norm_sail, parse_yes_no, score
from scoring_rules import Rules

ROSTER_FIELDS = (
    "boat_name", "sail_number", "hull_color", "sail_color", "division",
    "phrf", "furling_credit_eligible",
)

# Fields written by scoring. Reset to None whenever a crossing is rescored.
COMPUTED_FIELDS = (
    "division", "place", "matched_boat", "matched_sail", "match_method",
    "elapsed_seconds", "corrected_seconds", "phrf", "base_tcf", "credits",
    "credit_percent", "effective_tcf", "flags",
)

STATUS_SCORED = "SCORED"
STATUS_PENDING = "PENDING_ID"
STATUS_NO_START = "NO_RACE_START"


def clip_id_for(object_name: str) -> str:
    """Firestore document ID for a clip. IDs cannot contain '/'."""
    return object_name.replace("/", "__")


def build_crossing_docs(
    race_date: str,
    clip_id: str,
    clip_uri: str,
    video_start: str,
    crossings: list[dict],
    model: str,
) -> dict[str, dict]:
    """Turn Gemini's crossings for one clip into race_results documents, keyed by ID."""
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", clip_id)
    video_start_s = parse_clock(video_start)
    now = datetime.now(timezone.utc)
    docs: dict[str, dict] = {}
    for i, c in enumerate(crossings):
        finish = video_start_s + float(c["crossing_offset_seconds"])
        docs[f"{race_date}__{stem}__{i:02d}"] = {
            "race_date": race_date,
            "clip_uri": clip_uri,
            "clip_name": clip_id,
            "video_start": video_start,
            "finish_clock": finish,
            "finish_time": format_clock(finish),
            "detected": c,
            "model": model,
            "analyzed_at": now,
            "status": STATUS_NO_START,
            **{k: None for k in COMPUTED_FIELDS},
        }
    return docs


def roster_from_doc(doc_id: str, d: dict) -> dict:
    missing = [f for f in ROSTER_FIELDS if d.get(f) in (None, "")]
    if missing:
        raise ValueError(f"roster/{doc_id} is missing {', '.join(missing)}")
    eligible = d["furling_credit_eligible"]
    return {
        "boat_name": d["boat_name"],
        "sail_number": d["sail_number"],
        "hull_color": d["hull_color"],
        "sail_color": d["sail_color"],
        "division": d["division"],
        "phrf": float(d["phrf"]),
        "furling_credit_eligible": eligible if isinstance(eligible, bool)
        else parse_yes_no(str(eligible), d["boat_name"]),
    }


def roster_doc_id(sail_number: str) -> str:
    return "sail-" + (norm_sail(sail_number) or re.sub(r"\W+", "", sail_number).lower())


def rescore_day(store: Any, race_date: str, rules: Rules) -> tuple[dict, list[dict]]:
    """Recompute every crossing for a race date and write the outcome back.

    Needs the whole day because duplicate detection and ordering span clips.
    Returns (standings by division, PENDING_ID rows), as score_race.score does.
    """
    docs = store.crossings_for_date(race_date)
    if not docs:
        return {}, []

    start = store.race_start(race_date)
    if start is None:
        store.update_results({
            d["id"]: {"status": STATUS_NO_START, **{k: None for k in COMPUTED_FIELDS}}
            for d in docs
        })
        return {}, []

    race_start = parse_clock(start)
    events = []
    for d in docs:
        e = build_event(d["detected"], race_start, parse_clock(d["video_start"]), d["clip_uri"])
        e["event_id"] = d["id"]
        events.append(e)
    events.sort(key=lambda e: e["finish_clock"])

    standings, pending = score(events, store.roster(), rules)

    updates: dict[str, dict] = {}
    for rows in standings.values():
        for r in rows:
            updates[r["event_id"]] = {
                "status": STATUS_SCORED,
                "division": r["division"],
                "place": r["place"],
                "matched_boat": r["boat_name"],
                "matched_sail": r["sail_number"],
                "match_method": r["match_method"],
                "elapsed_seconds": r["elapsed_seconds"],
                "corrected_seconds": r["corrected_seconds"],
                "phrf": r["phrf"],
                "base_tcf": r["base_tcf"],
                "credits": r["credits"],
                "credit_percent": r["credit_percent"],
                "effective_tcf": r["effective_tcf"],
                "flags": r["flags"],
            }
    for r in pending:
        updates[r["event_id"]] = {
            "status": STATUS_PENDING,
            **{k: None for k in COMPUTED_FIELDS},
            "elapsed_seconds": r["elapsed_seconds"],
            "flags": r["flags"],
        }
    store.update_results(updates)
    return standings, pending


def decide_claim(
    data: dict, now: datetime, max_attempts: int, lease_seconds: int, uri: str
) -> tuple[str, int, dict | None]:
    """Pure decision for the clip ledger. Returns (verdict, attempts, fields to write).

    Verdicts: run (process it now), done, failed, busy (another delivery is working on it).
    """
    status, attempts = data.get("status"), data.get("attempts", 0)
    if status == "done":
        return "done", attempts, None
    if status == "failed":
        return "failed", attempts, None
    started = data.get("started_at")
    if status == "processing" and started and (now - started).total_seconds() < lease_seconds:
        return "busy", attempts, None
    if attempts >= max_attempts:
        return "failed", attempts, {"status": "failed", "error": "too many attempts"}
    return "run", attempts + 1, {
        "status": "processing", "attempts": attempts + 1, "started_at": now, "clip_uri": uri,
    }


class Store:
    """Firestore-backed implementation. Needs GOOGLE_CLOUD_PROJECT and credentials."""

    def __init__(self, db: Any = None):
        if db is None:
            from google.cloud import firestore

            db = firestore.Client(project=os.environ["GOOGLE_CLOUD_PROJECT"])
        self.db = db

    # -- roster -----------------------------------------------------------------
    def roster(self) -> list[dict]:
        return [roster_from_doc(s.id, s.to_dict()) for s in self.db.collection("roster").stream()]

    def seed_roster(self, rows: list[dict], prune: bool = False) -> tuple[int, list[str]]:
        """Upsert roster rows. With prune, delete boats that are not in `rows`."""
        keep = set()
        batch = self.db.batch()
        for r in rows:
            doc_id = roster_doc_id(r["sail_number"])
            keep.add(doc_id)
            batch.set(self.db.collection("roster").document(doc_id),
                      {f: r[f] for f in ROSTER_FIELDS})
        batch.commit()
        removed = []
        if prune:
            for s in self.db.collection("roster").stream():
                if s.id not in keep:
                    s.reference.delete()
                    removed.append(s.id)
        return len(rows), removed

    # -- race start -------------------------------------------------------------
    def race_start(self, race_date: str) -> str | None:
        snap = self.db.collection("races").document(race_date).get()
        return snap.to_dict().get("race_start") if snap.exists else None

    def set_race_start(self, race_date: str, race_start: str) -> None:
        parse_clock(race_start)  # validate
        self.db.collection("races").document(race_date).set({"race_start": race_start})

    # -- clip ledger ------------------------------------------------------------
    def claim_clip(
        self, clip_id: str, uri: str, max_attempts: int = 3, lease_seconds: int = 600
    ) -> tuple[str, int]:
        """Decide whether this delivery should process the clip.

        Returns (verdict, attempts). Verdict is one of: run, done, failed, busy.
        """
        from google.cloud import firestore

        ref = self.db.collection("clips").document(clip_id)
        now = datetime.now(timezone.utc)

        @firestore.transactional
        def txn(tx):
            snap = ref.get(transaction=tx)
            verdict, attempts, write = decide_claim(
                snap.to_dict() if snap.exists else {}, now, max_attempts, lease_seconds, uri
            )
            if write:
                tx.set(ref, write, merge=True)
            return verdict, attempts

        return txn(self.db.transaction())

    def finish_clip(self, clip_id: str, status: str, error: str | None = None,
                    crossings: int | None = None) -> None:
        self.db.collection("clips").document(clip_id).set(
            {"status": status, "error": error, "crossings": crossings,
             "finished_at": datetime.now(timezone.utc)},
            merge=True,
        )

    def reset_clip(self, clip_id: str) -> bool:
        ref = self.db.collection("clips").document(clip_id)
        existed = ref.get().exists
        ref.delete()
        return existed

    # -- crossings --------------------------------------------------------------
    def replace_crossings(self, clip_uri: str, docs: dict[str, dict]) -> None:
        """Replace all crossing docs for a clip (a retry may find a different set)."""
        from google.cloud.firestore_v1.base_query import FieldFilter

        col = self.db.collection("race_results")
        batch = self.db.batch()
        for s in col.where(filter=FieldFilter("clip_uri", "==", clip_uri)).stream():
            batch.delete(s.reference)
        for doc_id, data in docs.items():
            batch.set(col.document(doc_id), data)
        batch.commit()

    def crossings_for_date(self, race_date: str) -> list[dict]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        col = self.db.collection("race_results")
        return [{"id": s.id, **s.to_dict()}
                for s in col.where(filter=FieldFilter("race_date", "==", race_date)).stream()]

    def update_results(self, updates: dict[str, dict]) -> None:
        col = self.db.collection("race_results")
        items = list(updates.items())
        for i in range(0, len(items), 400):  # Firestore batches hold 500 writes
            batch = self.db.batch()
            for doc_id, fields in items[i:i + 400]:
                batch.update(col.document(doc_id), fields)
            batch.commit()
