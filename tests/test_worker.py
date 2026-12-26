"""Tests for the worker, rescoring and the clip ledger. No network or Firestore needed."""

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CLIPS_BUCKET", "proj-beercam-clips")
os.chdir(Path(__file__).resolve().parent.parent)  # worker loads rules.json from cwd

import firestore_store as fs  # noqa: E402
import worker  # noqa: E402
from score_race import load_roster  # noqa: E402
from scoring_rules import load_rules  # noqa: E402

BUCKET = "proj-beercam-clips"
CLIP = "finish_20250614_184110.mp4"
RULES = load_rules("rules.json")


class FakeStore:
    """In-memory stand-in for firestore_store.Store."""

    def __init__(self, race_start="18:30:00"):
        self._roster = load_roster("roster.example.csv")
        self._race_start = race_start
        self.results: dict[str, dict] = {}
        self.clips: dict[str, dict] = {}

    def roster(self):
        return self._roster

    def race_start(self, d):
        return self._race_start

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

    def update_results(self, updates):
        for k, v in updates.items():
            self.results[k].update(v)


def crossing(offset, sail=None, name=None, desc="x", conf="high", jacket=False):
    return {
        "crossing_offset_seconds": offset, "sail_number": sail, "boat_name": name,
        "visual_description": desc, "confidence": conf, "overlap_warning": False,
        "life_jacket_waved": jacket, "credit_notes": None,
    }


@pytest.fixture
def store(monkeypatch):
    s = FakeStore()
    monkeypatch.setattr(worker, "get_store", lambda: s)
    return s


def post(client, name=CLIP, bucket=BUCKET, etype=worker.FINALIZED):
    return client.post("/", json={"bucket": bucket, "name": name},
                       headers={"ce-type": etype})


@pytest.fixture
def client():
    return worker.app.test_client()


def test_full_flow_scores_and_stores(store, client, monkeypatch):
    monkeypatch.setattr(worker, "run_analysis", lambda uri: [
        crossing(3.0, sail="USA 1411", jacket=True),
        crossing(12.0, desc="unknown hull", conf="low"),
    ])
    r = post(client)
    assert r.status_code == 200
    docs = {d["detected"]["crossing_offset_seconds"]: d for d in store.results.values()}
    won = docs[3.0]
    assert won["status"] == "SCORED"
    assert won["matched_boat"] == "Second Wind"
    assert won["credit_percent"] == 6.0  # 2% furling (roster) + 4% no spinnaker
    assert won["clip_uri"] == f"gs://{BUCKET}/{CLIP}"
    assert won["place"] == 1
    # 18:41:10 + 3 s - 18:30:00 = 673 s elapsed; 673 * 650/643 * 0.94 = 639.5
    assert won["elapsed_seconds"] == 673.0
    assert won["corrected_seconds"] == pytest.approx(639.5, abs=0.1)
    assert docs[12.0]["status"] == "PENDING_ID"
    assert store.clips[CLIP]["status"] == "done"


def test_no_race_start_keeps_crossings_unscored(store, client, monkeypatch):
    store._race_start = None
    monkeypatch.setattr(worker, "run_analysis", lambda uri: [crossing(3.0, sail="USA 1411")])
    assert post(client).status_code == 200
    (doc,) = store.results.values()
    assert doc["status"] == "NO_RACE_START"
    assert doc["corrected_seconds"] is None


def test_second_clip_rescoring_flags_duplicate(store, client, monkeypatch):
    monkeypatch.setattr(worker, "run_analysis", lambda uri: [crossing(3.0, sail="USA 1411")])
    post(client, "finish_20250614_184110.mp4")
    post(client, "finish_20250614_184210.mp4")
    statuses = sorted(d["status"] for d in store.results.values())
    assert statuses == ["PENDING_ID", "SCORED"]
    dup = next(d for d in store.results.values() if d["status"] == "PENDING_ID")
    assert any(f.startswith("duplicate_of") for f in dup["flags"])


@pytest.mark.parametrize("kwargs", [
    {"name": "notes.txt"},
    {"name": "finish_20250614_184110.MOV"},
    {"bucket": "someone-elses-bucket"},
    {"etype": "google.cloud.storage.object.v1.deleted"},
    {"name": "random_name.mp4"},
])
def test_skips_without_calling_gemini(store, client, monkeypatch, kwargs):
    def boom(uri):
        raise AssertionError("Gemini must not be called")
    monkeypatch.setattr(worker, "run_analysis", boom)
    assert post(client, **kwargs).status_code == 200
    assert store.results == {}


def test_duplicate_delivery_does_not_rerun_gemini(store, client, monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "run_analysis", lambda uri: calls.append(uri) or [])
    post(client)
    post(client)
    assert len(calls) == 1


def test_transient_failure_retries_then_gives_up(store, client, monkeypatch):
    def flaky(uri):
        raise RuntimeError("503 unavailable")
    monkeypatch.setattr(worker, "run_analysis", flaky)
    codes = [post(client).status_code for _ in range(4)]
    assert codes == [500, 500, 200, 200]  # third attempt is the last, then skipped
    assert store.clips[CLIP]["status"] == "failed"


def test_permanent_api_error_is_not_retried(store, client, monkeypatch):
    from google.genai import errors

    def bad(uri):
        raise errors.ClientError(403, {"error": {"message": "denied", "status": "PERMISSION_DENIED"}})
    monkeypatch.setattr(worker, "run_analysis", bad)
    assert post(client).status_code == 200
    assert store.clips[CLIP]["status"] == "failed"


def test_concurrent_delivery_gets_503(store, client, monkeypatch):
    store.clips[CLIP] = {"status": "processing", "attempts": 1,
                         "started_at": datetime.now(timezone.utc)}
    monkeypatch.setattr(worker, "run_analysis", lambda uri: [])
    assert post(client).status_code == 503


def test_stale_lease_is_taken_over():
    old = datetime.now(timezone.utc) - timedelta(minutes=30)
    verdict, attempts, _ = fs.decide_claim(
        {"status": "processing", "attempts": 1, "started_at": old},
        datetime.now(timezone.utc), 3, 600, "gs://b/x.mp4")
    assert (verdict, attempts) == ("run", 2)


def test_roster_doc_validation():
    with pytest.raises(ValueError):
        fs.roster_from_doc("sail-1", {"boat_name": "x"})
    ok = fs.roster_from_doc("sail-1274", {
        "boat_name": "A", "sail_number": "USA 1", "hull_color": "red", "sail_color": "white",
        "division": "Spinnaker", "phrf": 93, "furling_credit_eligible": True})
    assert ok["phrf"] == 93.0 and ok["furling_credit_eligible"] is True


def test_roster_doc_id_is_stable():
    assert fs.roster_doc_id("USA 1274") == fs.roster_doc_id("usa-1274") == "sail-1274"


def test_health(client):
    assert client.get("/").status_code == 200
