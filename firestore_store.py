"""Firestore persistence for BEERCAM, plus the race-day logic that uses it.

Collections (all in the project's (default) database):

  roster        one doc per boat: boat_name, sail_number, hull_color, sail_color,
                loa_ft, multihull, phrf, furling_credit_eligible
  series        one doc per series (id like 2025-summer): kind (summer or winter),
                name, start_date, end_date. Entered by hand each year.
  races         one doc per race date (id YYYY-MM-DD), created on the first clip or
                command for that date: series_id, kind, starts {division: HH:MM:SS},
                cutoff, status (open or final), and what people have said about who
                raced: entries (sail numbers reported as starters, or None),
                excluded (sail numbers judged not racing), confirmed (sail numbers
                a reviewer confirmed were racing)
  race_results  one doc per detected crossing. `detected` holds what Gemini reported.
                Other fields hold the clip link and the live scoring outcome.
                `dismissed` is set by a person and survives rescoring.
  finals        one immutable snapshot per finalized race. Standings and stats are
                computed from these, never from race_results.
  clips         processing ledger, one doc per clip: status, attempts, error.

`Store` is a thin wrapper over Firestore. The functions above it hold the logic and
only call Store methods, so they can be tested with an in-memory stand-in.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any

from beercam_common import format_clock, parse_clock
from score_race import build_event, match_boat, norm_sail, parse_yes_no, score
from scoring_rules import Rules

ROSTER_FIELDS = (
    "boat_name", "sail_number", "hull_color", "sail_color", "loa_ft", "multihull",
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
STATUS_LATE = "AFTER_CUTOFF"
STATUS_NO_RACE = "NO_RACE"  # no series covers the date, so no start times are known
STATUS_EXCLUDED = "NOT_RACING"  # a person decided the boat was not racing
STATUS_DISMISSED = "DISMISSED"  # a person decided the crossing does not count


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
            "status": STATUS_NO_RACE,
            **{k: None for k in COMPUTED_FIELDS},
        }
    return docs


def build_manual_doc(
    race_date: str, boat: dict, finish_time: str, no_spinnaker: bool = False,
    note: str | None = None,
) -> tuple[str, dict]:
    """A race_results document for a boat the video missed, with a finish time given by hand.

    finish_time is wall-clock, HH:MM:SS or HH:MM:SS.s. It is stored like any other crossing
    (the "clip" starts at the finish and the offset is zero), so scoring, credits, review
    and finalizing treat it the same way. It is not tied to a clip, so reprocessing a clip
    never removes it. Remove it with `dismiss`.
    """
    finish = parse_clock(finish_time)
    stamp = re.sub(r"\D", "", format_clock(finish, 0))
    clip_id = f"manual-{norm_sail(boat['sail_number'])}-{stamp}"
    detected = {
        "crossing_offset_seconds": 0.0,
        "sail_number": boat["sail_number"],
        "boat_name": boat["boat_name"],
        "visual_description": "Added by hand",
        "confidence": "high",
        "overlap_warning": False,
        "life_jacket_waved": bool(no_spinnaker),
        "credit_notes": note or "Added by hand",
        "racing_status": "racing",
        "racing_notes": None,
        "added_by_hand": True,
    }
    docs = build_crossing_docs(race_date, clip_id, f"manual:{clip_id}", format_clock(finish, 1),
                               [detected], "manual")
    (doc_id, doc), = docs.items()
    doc["manual"] = True
    return doc_id, doc


# -- roster -----------------------------------------------------------------------

def roster_from_doc(doc_id: str, d: dict) -> dict:
    missing = [f for f in ROSTER_FIELDS if d.get(f) in (None, "")]
    if missing:
        raise ValueError(f"roster/{doc_id} is missing {', '.join(missing)}")

    def flag(name: str) -> bool:
        v = d[name]
        return v if isinstance(v, bool) else parse_yes_no(str(v), d["boat_name"], name)

    return {
        "boat_name": d["boat_name"],
        "sail_number": d["sail_number"],
        "hull_color": d["hull_color"],
        "sail_color": d["sail_color"],
        "loa_ft": float(d["loa_ft"]),
        "multihull": flag("multihull"),
        "phrf": float(d["phrf"]),
        "furling_credit_eligible": flag("furling_credit_eligible"),
    }


def roster_doc_id(sail_number: str) -> str:
    return "sail-" + (norm_sail(sail_number) or re.sub(r"\W+", "", sail_number).lower())


def resolve_entries(roster: list[dict], sail_numbers: list[str]) -> tuple[list[str], list[str]]:
    """Map typed sail numbers to the roster's spelling. Returns (resolved, unknown)."""
    by_sail = {norm_sail(b["sail_number"]): b["sail_number"] for b in roster}
    resolved, unknown = [], []
    for s in sail_numbers:
        key = norm_sail(s)
        if key in by_sail:
            if by_sail[key] not in resolved:
                resolved.append(by_sail[key])
        else:
            unknown.append(s)
    return resolved, unknown


# -- series and races -------------------------------------------------------------

def find_series(series: list[dict], race_date: str) -> dict | None:
    """The series whose date range includes race_date (ISO dates compare as strings)."""
    for s in series:
        if s["start_date"] <= race_date <= s["end_date"]:
            return s
    return None


def check_series(series: list[dict], new: dict) -> None:
    """Raise ValueError if `new` is malformed or overlaps another series."""
    if new["start_date"] > new["end_date"]:
        raise ValueError("series start_date is after end_date")
    for s in series:
        if s["id"] != new["id"] and not (
            new["end_date"] < s["start_date"] or new["start_date"] > s["end_date"]
        ):
            raise ValueError(f"overlaps series {s['id']} ({s['start_date']} to {s['end_date']})")


def ensure_race(store: Any, race_date: str, rules: Rules) -> dict | None:
    """Return the race doc for a date, creating it from the series defaults if needed.

    Returns None when no series covers the date. Races are created on demand, so dates
    with no clips and no commands (rained out, Midwinter day) simply never exist.
    """
    race = store.get_race(race_date)
    if race:
        return race
    series = find_series(store.list_series(), race_date)
    if series is None:
        return None
    st = rules.series_types[series["kind"]]
    race = {
        "race_date": race_date,
        "series_id": series["id"],
        "kind": series["kind"],
        "starts": {d: format_clock(t, 0) for d, t in st.default_starts.items()},
        "cutoff": format_clock(st.cutoff, 0),
        "entries": None,
        "excluded": [],
        "confirmed": [],
        "status": "open",
    }
    store.put_race(race_date, race)
    return race


# -- live scoring -----------------------------------------------------------------

def rescore_day(store: Any, race_date: str, rules: Rules) -> tuple[dict, list[dict], list[dict]]:
    """Recompute every crossing for a race date and write the outcome back.

    Needs the whole day because duplicate detection and ordering span clips.
    Returns (standings by division, PENDING_ID rows, after-cutoff rows).
    """
    docs = store.crossings_for_date(race_date)
    if not docs:
        return {}, [], []

    blank = {k: None for k in COMPUTED_FIELDS}
    race = ensure_race(store, race_date, rules)
    if race is None:
        store.update_results({d["id"]: {"status": STATUS_NO_RACE, **blank} for d in docs})
        return {}, [], []

    starts = {div: parse_clock(t) for div, t in race["starts"].items()}
    cutoff = parse_clock(race["cutoff"]) if race.get("cutoff") else None
    roster = store.roster()
    excluded = {norm_sail(x) for x in race.get("excluded") or []}
    confirmed = {norm_sail(x) for x in race.get("confirmed") or []}

    updates: dict[str, dict] = {}
    events = []
    for d in docs:
        if d.get("dismissed"):
            updates[d["id"]] = {**blank, "status": STATUS_DISMISSED}
            continue
        e = build_event(d["detected"], parse_clock(d["video_start"]), d["clip_uri"])
        e["event_id"] = d["id"]
        boat, _ = match_boat(e, roster)
        if boat is not None and norm_sail(boat["sail_number"]) in excluded:
            updates[d["id"]] = {**blank, "status": STATUS_EXCLUDED, "matched_boat": boat["boat_name"],
                                "matched_sail": boat["sail_number"], "flags": ["excluded_not_racing"]}
            continue
        events.append(e)
    events.sort(key=lambda e: e["finish_clock"])

    standings, pending, late = score(events, roster, rules, race["kind"], starts, cutoff)

    # A reviewer's confirmation settles the "possible non-racer" hint.
    for r in [r for rows in standings.values() for r in rows] + late:
        if norm_sail(r["sail_number"]) in confirmed and "possible_non_racer" in r["flags"]:
            r["flags"] = [f for f in r["flags"] if f != "possible_non_racer"] + ["confirmed_racing"]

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
    for r in late:
        updates[r["event_id"]] = {
            **blank, "status": STATUS_LATE, "division": r["division"],
            "matched_boat": r["boat_name"], "matched_sail": r["sail_number"],
            "match_method": r["match_method"], "elapsed_seconds": r["elapsed_seconds"],
            "flags": r["flags"],
        }
    for r in pending:
        updates[r["event_id"]] = {**blank, "status": STATUS_PENDING, "flags": r["flags"]}
    store.update_results(updates)
    return standings, pending, late


# -- finalizing -------------------------------------------------------------------

def needs_review(standings: dict, late: list[dict]) -> list[str]:
    """Boats the video suggests were not racing, which nobody has confirmed or excluded."""
    rows = [r for rs in standings.values() for r in rs] + late
    return sorted({r["boat_name"] for r in rows if "possible_non_racer" in r["flags"]})


def build_final(
    race: dict,
    series: dict,
    standings: dict,
    late: list[dict],
    roster: list[dict],
    rules: Rules,
    dropped_pending: int = 0,
) -> dict:
    """Snapshot a race as every boat that took part, finished or not.

    Participants are the committee's entry list (race["entries"]) plus anyone who
    crossed the line. Entered boats with no scored finish are DNF.
    """
    kind = race["kind"]
    by_sail = {norm_sail(b["sail_number"]): b for b in roster}
    entries = race.get("entries")
    entered = {norm_sail(s) for s in entries} if entries is not None else None
    excluded = {norm_sail(s) for s in race.get("excluded") or []}
    confirmed = {norm_sail(s) for s in race.get("confirmed") or []}

    results: list[dict] = []
    seen: set[str] = set()

    def evidence(sail: str, credits: list[dict], flags: list[str] = ()) -> list[str]:
        """Why we believe the boat took part. 'finish' alone means it was only assumed."""
        key = norm_sail(sail)
        out = ["finish"]
        if entered is not None and key in entered:
            out.append("entry_list")
        if any(c["name"] == "no_spinnaker" for c in credits):
            out.append("life_jacket")
        if key in confirmed:
            out.append("confirmed_by_reviewer")
        if "added_by_hand" in flags:
            out.append("added_by_hand")
        return out

    def note(sail: str) -> list[str]:
        if entered is not None and norm_sail(sail) not in entered:
            return ["finished_but_not_on_entry_list"]
        return []

    for rows in standings.values():
        for r in rows:
            seen.add(norm_sail(r["sail_number"]))
            results.append({
                "boat_name": r["boat_name"], "sail_number": r["sail_number"],
                "division": r["division"], "status": "FINISHED", "place": r["place"],
                "finish_time": r["finish_time"], "elapsed_seconds": r["elapsed_seconds"],
                "corrected_seconds": r["corrected_seconds"], "phrf": r["phrf"],
                "base_tcf": r["base_tcf"], "credit_percent": r["credit_percent"],
                "credits": r["credits"], "dnf_reason": None,
                "evidence": evidence(r["sail_number"], r["credits"], r["flags"]),
                "flags": r["flags"] + note(r["sail_number"]),
            })
    for r in late:
        seen.add(norm_sail(r["sail_number"]))
        results.append({
            "boat_name": r["boat_name"], "sail_number": r["sail_number"],
            "division": r["division"], "status": "DNF", "place": None,
            "finish_time": r["finish_time"], "elapsed_seconds": r["elapsed_seconds"],
            "corrected_seconds": None, "phrf": None, "base_tcf": None,
            "credit_percent": None, "credits": [], "dnf_reason": "after_cutoff",
            "evidence": evidence(r["sail_number"], [], r["flags"]),
            "flags": r["flags"] + note(r["sail_number"]),
        })
    for key in sorted(entered or ()):
        if key in seen or key in excluded:
            continue
        boat = by_sail.get(key)
        if boat is None:
            raise ValueError(f"entry {key!r} is no longer in the roster")
        results.append({
            "boat_name": boat["boat_name"], "sail_number": boat["sail_number"],
            "division": rules.division_for(kind, boat), "status": "DNF", "place": None,
            "finish_time": None, "elapsed_seconds": None, "corrected_seconds": None,
            "phrf": boat["phrf"], "base_tcf": None, "credit_percent": None, "credits": [],
            "dnf_reason": "did_not_finish", "evidence": ["entry_list"], "flags": [],
        })

    results.sort(key=lambda r: (r["division"], r["status"] != "FINISHED",
                                r["place"] or 0, r["boat_name"]))
    return {
        "race_date": race["race_date"],
        "series_id": series["id"],
        "series_name": series.get("name") or series["id"],
        "kind": kind,
        "starts": race["starts"],
        "cutoff": race.get("cutoff"),
        "entries_recorded": entries is not None,
        "excluded": list(race.get("excluded") or []),
        "dropped_pending": dropped_pending,
        "finalized_at": datetime.now(timezone.utc),
        "results": results,
    }


# -- clip ledger ------------------------------------------------------------------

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

    # -- series and races ---------------------------------------------------------
    def list_series(self) -> list[dict]:
        return [{"id": s.id, **s.to_dict()} for s in self.db.collection("series").stream()]

    def put_series(self, series_id: str, data: dict) -> None:
        self.db.collection("series").document(series_id).set(data)

    def get_race(self, race_date: str) -> dict | None:
        snap = self.db.collection("races").document(race_date).get()
        return snap.to_dict() if snap.exists else None

    def put_race(self, race_date: str, data: dict) -> None:
        # Whole-document write: division names such as "Fast/Big" are map keys.
        self.db.collection("races").document(race_date).set(data)

    # -- finals ---------------------------------------------------------------------
    def save_final(self, race_date: str, data: dict) -> None:
        self.db.collection("finals").document(race_date).set(data)

    def delete_final(self, race_date: str) -> bool:
        ref = self.db.collection("finals").document(race_date)
        existed = ref.get().exists
        ref.delete()
        return existed

    def finals_for_series(self, series_id: str) -> list[dict]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        col = self.db.collection("finals")
        return [s.to_dict() for s in col.where(filter=FieldFilter("series_id", "==", series_id)).stream()]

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

    def put_crossing(self, doc_id: str, data: dict) -> None:
        self.db.collection("race_results").document(doc_id).set(data)

    def set_dismissed(self, doc_id: str, dismissed: bool) -> None:
        ref = self.db.collection("race_results").document(doc_id)
        if not ref.get().exists:
            raise ValueError(f"no crossing with id {doc_id!r}")
        ref.update({"dismissed": dismissed})

    def update_results(self, updates: dict[str, dict]) -> None:
        col = self.db.collection("race_results")
        items = list(updates.items())
        for i in range(0, len(items), 400):  # Firestore batches hold 500 writes
            batch = self.db.batch()
            for doc_id, fields in items[i:i + 400]:
                batch.update(col.document(doc_id), fields)
            batch.commit()
