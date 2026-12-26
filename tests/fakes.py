"""In-memory stand-in for firestore_store.Store, shared by the tests."""

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import firestore_store as fs  # noqa: E402
from score_race import load_roster  # noqa: E402

SUMMER = {"id": "2025-summer", "kind": "summer", "name": "Friday Night Beercans 2025",
          "start_date": "2025-03-14", "end_date": "2025-09-26"}
WINTER = {"id": "2025-winter", "kind": "winter", "name": "Sunday Chowder Series 2025-26",
          "start_date": "2025-11-02", "end_date": "2026-03-08"}


class FakeStore:
    def __init__(self, series=None):
        self._roster = load_roster(str(ROOT / "roster.example.csv"))
        self.series = list(series if series is not None else [SUMMER, WINTER])
        self.races: dict[str, dict] = {}
        self.finals: dict[str, dict] = {}
        self.results: dict[str, dict] = {}
        self.clips: dict[str, dict] = {}

    def roster(self):
        return self._roster

    def list_series(self):
        return self.series

    def put_series(self, series_id, data):
        self.series = [s for s in self.series if s["id"] != series_id] + [{"id": series_id, **data}]

    def get_race(self, d):
        return self.races.get(d)

    def put_race(self, d, data):
        self.races[d] = data

    def save_final(self, d, data):
        self.finals[d] = data

    def delete_final(self, d):
        return self.finals.pop(d, None) is not None

    def finals_for_series(self, series_id):
        return [f for f in self.finals.values() if f["series_id"] == series_id]

    def claim_clip(self, clip_id, uri, max_attempts=3, lease_seconds=600):
        verdict, attempts, write = fs.decide_claim(
            self.clips.get(clip_id, {}), datetime.now(timezone.utc), max_attempts,
            lease_seconds, uri)
        if write:
            self.clips.setdefault(clip_id, {}).update(write)
        return verdict, attempts

    def finish_clip(self, clip_id, status, error=None, crossings=None):
        self.clips.setdefault(clip_id, {}).update(
            {"status": status, "error": error, "crossings": crossings})

    def replace_crossings(self, clip_uri, docs):
        self.results = {k: v for k, v in self.results.items() if v["clip_uri"] != clip_uri}
        self.results.update(docs)

    def crossings_for_date(self, d):
        return [{"id": k, **v} for k, v in self.results.items() if v["race_date"] == d]

    def put_crossing(self, doc_id, data):
        self.results[doc_id] = data

    def update_results(self, updates):
        for k, v in updates.items():
            self.results[k].update(v)


def crossing(offset, sail=None, name=None, desc="x", conf="high", jacket=False, racing=None):
    return {
        "racing_status": racing, "racing_notes": None,
        "crossing_offset_seconds": offset, "sail_number": sail, "boat_name": name,
        "visual_description": desc, "confidence": conf, "overlap_warning": False,
        "life_jacket_waved": jacket, "credit_notes": None,
    }


def add_clip(store, name, crossings, race_date, video_start):
    """Store a clip's crossings the way the worker would."""
    docs = fs.build_crossing_docs(race_date, name, f"gs://b/{name}", video_start,
                                  crossings, "test-model")
    store.replace_crossings(f"gs://b/{name}", docs)
