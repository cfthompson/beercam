"""Divisions, start times, cutoff, finalizing, standings, stats and the public page."""

import os
from datetime import datetime, timezone

import pytest

from fakes import ROOT, WINTER, FakeStore, add_clip, crossing

os.chdir(ROOT)

import firestore_store as fs  # noqa: E402
from scoring_rules import load_rules  # noqa: E402
from series_stats import compute_series  # noqa: E402
from standings_page import render_index, render_series_page  # noqa: E402

RULES = load_rules("rules.json")
DAY = "2025-06-13"  # a summer Friday


def boat(loa, phrf, multihull=False):
    return {"loa_ft": loa, "phrf": phrf, "multihull": multihull}


@pytest.mark.parametrize("b,expected", [
    (boat(34.5, 93), "Fast/Big"),
    (boat(29, 172), "Fast/Big"),         # both limits are inclusive
    (boat(28.9, 100), "Slow/Small"),     # under 29 ft, however fast the rating
    (boat(24, 69), "Slow/Small"),        # a Melges 24
    (boat(35, 173), "Slow/Small"),       # PHRF 173 and up
    (boat(27, 108, True), "Fast/Big"),   # multihulls are fast
    (boat(20, 300, True), "Fast/Big"),
])
def test_summer_divisions(b, expected):
    assert RULES.division_for("summer", b) == expected


def test_winter_has_one_division():
    assert RULES.division_for("winter", boat(24, 69)) == "Fleet"
    assert RULES.division_for("winter", boat(40, 300, True)) == "Fleet"


def test_races_are_created_from_series_defaults():
    s = FakeStore()
    race = fs.ensure_race(s, DAY, RULES)
    assert race["series_id"] == "2025-summer"
    assert race["starts"] == {"Slow/Small": "18:45:00", "Fast/Big": "18:50:00"}
    assert race["cutoff"] == "22:00:00" and race["entries"] is None
    assert fs.ensure_race(s, "2025-07-01", RULES)["series_id"] == "2025-summer"
    assert fs.ensure_race(s, "2025-10-10", RULES) is None  # between series
    winter = fs.ensure_race(s, "2025-11-09", RULES)
    assert winter["starts"] == {"Fleet": "13:00:00"} and winter["cutoff"] == "17:00:00"


def test_each_division_uses_its_own_start():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411"), crossing(10, sail="USA 5518")],
             DAY, "19:00:00")
    standings, pending, late = fs.rescore_day(s, DAY, RULES)
    fast = standings["Fast/Big"][0]
    slow = standings["Slow/Small"][0]
    assert fast["boat_name"] == "Second Wind" and fast["elapsed_seconds"] == 600.0   # 19:00:00 - 18:50
    assert slow["boat_name"] == "Lazy Daze" and slow["elapsed_seconds"] == 910.0     # 19:00:10 - 18:45


def test_postponement_changes_elapsed():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411")], DAY, "19:00:00")
    fs.rescore_day(s, DAY, RULES)
    race = s.get_race(DAY)
    race["starts"]["Fast/Big"] = "18:55:00"
    s.put_race(DAY, race)
    standings, *_ = fs.rescore_day(s, DAY, RULES)
    assert standings["Fast/Big"][0]["elapsed_seconds"] == 300.0


def test_finish_before_start_is_not_scored():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411")], DAY, "18:48:00")  # Fast/Big starts 18:50
    standings, pending, late = fs.rescore_day(s, DAY, RULES)
    assert standings == {} and pending[0]["flags"][-1].startswith("finished_before_start")


def test_after_cutoff_is_dnf_and_does_not_score():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411"), crossing(5, sail="USA 5518")],
             DAY, "21:59:58")
    standings, pending, late = fs.rescore_day(s, DAY, RULES)
    assert [r["boat_name"] for r in standings["Fast/Big"]] == ["Second Wind"]
    assert [r["boat_name"] for r in late] == ["Lazy Daze"]
    assert s.results[[k for k, v in s.results.items() if v["status"] == "AFTER_CUTOFF"][0]]["division"] == "Slow/Small"


def test_winter_race_scores_in_one_division():
    s = FakeStore(series=[WINTER])
    add_clip(s, "a.mp4", [crossing(0, sail="USA 782"), crossing(30, sail="USA 1411")],
             "2025-11-09", "13:30:00")
    standings, *_ = fs.rescore_day(s, "2025-11-09", RULES)
    assert list(standings) == ["Fleet"]
    assert len(standings["Fleet"]) == 2


def finalize(s, day, entries=None):
    standings, pending, late = fs.rescore_day(s, day, RULES)
    race = s.get_race(day)
    if entries is not None:
        race["entries"], unknown = fs.resolve_entries(s.roster(), entries)
        assert not unknown
    series = fs.find_series(s.list_series(), day)
    final = fs.build_final(race, series, standings, late, s.roster(), RULES)
    s.save_final(day, final)
    return final


def test_finalize_adds_dnfs_from_the_entry_list():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411")], DAY, "19:00:00")
    final = finalize(s, DAY, entries=["USA 1411", "usa-1274", "USA 5518"])
    by = {r["boat_name"]: r for r in final["results"]}
    assert by["Second Wind"]["status"] == "FINISHED" and by["Second Wind"]["place"] == 1
    assert by["Gust Buster"]["status"] == "DNF" and by["Gust Buster"]["division"] == "Fast/Big"
    assert by["Lazy Daze"]["division"] == "Slow/Small"
    assert by["Lazy Daze"]["dnf_reason"] == "did_not_finish"


def test_finisher_missing_from_entry_list_is_kept_and_flagged():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411")], DAY, "19:00:00")
    final = finalize(s, DAY, entries=["USA 1274"])
    row = next(r for r in final["results"] if r["boat_name"] == "Second Wind")
    assert "finished_but_not_on_entry_list" in row["flags"]


def test_without_entries_only_finishers_count_as_entered():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411")], DAY, "19:00:00")
    final = finalize(s, DAY)
    assert [r["boat_name"] for r in final["results"]] == ["Second Wind"]
    assert final["entries_recorded"] is False


def test_unknown_entries_are_reported():
    resolved, unknown = fs.resolve_entries(FakeStore().roster(), ["USA 1274", "USA 9999"])
    assert resolved == ["USA 1274"] and unknown == ["USA 9999"]


def test_series_cannot_overlap():
    with pytest.raises(ValueError):
        fs.check_series([{"id": "a", "start_date": "2025-03-01", "end_date": "2025-09-30"}],
                        {"id": "b", "start_date": "2025-09-30", "end_date": "2025-12-01"})
    fs.check_series([{"id": "a", "start_date": "2025-03-01", "end_date": "2025-09-30"}],
                    {"id": "b", "start_date": "2025-10-01", "end_date": "2025-12-01"})


# -- standings and stats -----------------------------------------------------------

def row(name, sail, div, place, corrected=None, credits=(), status="FINISHED"):
    finished = status == "FINISHED"
    return {
        "boat_name": name, "sail_number": sail, "division": div, "status": status,
        "place": place if finished else None,
        "elapsed_seconds": 1000.0 if finished else None,
        "corrected_seconds": (corrected or 1000.0 + place) if finished else None,
        "credit_percent": 6.0 if credits else 0.0,
        "credits": [{"name": c, "percent": 2.0} for c in credits],
        "dnf_reason": None if finished else "did_not_finish", "flags": [],
    }


def final_doc(day, rows):
    return {"race_date": day, "series_id": "2025-summer", "starts": {}, "cutoff": "22:00:00",
            "results": rows}


FINALS = [
    final_doc("2025-06-06", [row("A", "1", "Fast/Big", 1, 1000), row("B", "2", "Fast/Big", 2, 1010),
                             row("C", "3", "Slow/Small", 1)]),
    final_doc("2025-06-13", [row("A", "1", "Fast/Big", 2, 1020), row("B", "2", "Fast/Big", 1, 1000),
                             row("C", "3", "Slow/Small", 1, credits=["no_spinnaker"]),
                             row("D", "4", "Slow/Small", 0, status="DNF")]),
    final_doc("2025-06-20", [row("A", "1", "Fast/Big", 1, 1000), row("C", "3", "Slow/Small", 1)]),
]


def test_standings_rank_by_firsts_and_ties_share_a_rank():
    fast = compute_series(FINALS)["divisions"]["Fast/Big"]
    a, b = fast
    assert (a["boat_name"], a["firsts"], a["rank"]) == ("A", 2, 1)
    assert (b["boat_name"], b["firsts"], b["rank"]) == ("B", 1, 2)

    tied = compute_series(FINALS[:2])["divisions"]["Fast/Big"]  # A and B each won once
    assert [r["rank"] for r in tied] == [1, 1] and all(r["tied"] for r in tied)


def test_boat_stats():
    slow = {r["boat_name"]: r for r in compute_series(FINALS)["divisions"]["Slow/Small"]}
    c, d = slow["C"], slow["D"]
    assert (c["entered"], c["finished"], c["dnf"], c["firsts"]) == (3, 3, 0, 3)
    assert c["finish_rate"] == 1.0 and c["no_spinnaker_races"] == 1
    assert (d["entered"], d["finished"], d["dnf"]) == (1, 0, 1)
    assert d["avg_place"] is None and d["finish_rate"] == 0.0
    a = next(r for r in compute_series(FINALS)["divisions"]["Fast/Big"] if r["boat_name"] == "A")
    assert a["avg_place"] == pytest.approx(1.33, abs=0.01)
    assert a["longest_streak"] == 3
    # behind the winner: 0, 2% (1020 vs 1000), 0
    assert a["avg_pct_behind_winner"] == pytest.approx(0.67, abs=0.01)


def test_streak_breaks_when_a_race_is_missed():
    stats = compute_series(FINALS)
    b = next(r for r in stats["divisions"]["Fast/Big"] if r["boat_name"] == "B")
    assert b["entered"] == 2 and b["longest_streak"] == 2  # raced 06-06 and 06-13, skipped 06-20


def test_series_summary():
    s = compute_series(FINALS)["summary"]
    assert s["races_held"] == 3 and s["unique_boats"] == 4
    assert s["total_entries"] == 3 + 4 + 2
    assert s["closest_finish"]["margin_seconds"] == 10.0  # 06-06 Fast/Big, 1000 vs 1010
    assert s["most_wins"]["boats"] == ["C"] and s["most_wins"]["wins"] == 3


def test_empty_series():
    stats = compute_series([])
    assert stats["divisions"] == {} and stats["summary"]["races_held"] == 0


# -- public page ---------------------------------------------------------------------

def test_series_page_contents_and_escaping():
    nasty = [final_doc("2025-06-06", [row("<script>x</script>", "1", "Fast/Big", 1, 1000)])]
    html = render_series_page({"id": "2025-summer", "name": "Beercans", "start_date": "2025-03-14",
                               "end_date": "2025-09-26"}, nasty,
                              datetime(2025, 7, 1, tzinfo=timezone.utc))
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "Fast/Big standings" in html and "Race results" in html and "2025-06-06" in html


def test_pages_with_no_races_do_not_crash():
    series = {"id": "2025-summer", "name": "Beercans", "start_date": "2025-03-14",
              "end_date": "2025-09-26"}
    assert "No races have been posted" in render_series_page(series, [])
    assert "2025-summer.html" in render_index([(series, [])])
    assert "No series yet" in render_index([])


# -- who was actually racing --------------------------------------------------------

def test_not_racing_hint_flags_the_boat_but_still_scores_it():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411", racing="not_racing")], DAY, "19:00:00")
    standings, pending, late = fs.rescore_day(s, DAY, RULES)
    row = standings["Fast/Big"][0]
    assert "possible_non_racer" in row["flags"]
    assert fs.needs_review(standings, late) == ["Second Wind"]


def test_waving_a_life_jacket_overrides_the_not_racing_hint():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411", racing="not_racing", jacket=True)],
             DAY, "19:00:00")
    standings, _, late = fs.rescore_day(s, DAY, RULES)
    assert "possible_non_racer" not in standings["Fast/Big"][0]["flags"]
    assert fs.needs_review(standings, late) == []


def test_unclear_and_racing_are_not_flagged():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411", racing="unclear"),
                          crossing(5, sail="USA 1274", racing="racing"),
                          crossing(9, sail="USA 782")], DAY, "19:00:00")
    standings, _, late = fs.rescore_day(s, DAY, RULES)
    assert fs.needs_review(standings, late) == []


def test_reviewer_confirmation_settles_the_hint():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411", racing="not_racing")], DAY, "19:00:00")
    fs.rescore_day(s, DAY, RULES)
    race = s.get_race(DAY)
    race["confirmed"] = ["USA 1411"]
    s.put_race(DAY, race)
    standings, _, late = fs.rescore_day(s, DAY, RULES)
    flags = standings["Fast/Big"][0]["flags"]
    assert "possible_non_racer" not in flags and "confirmed_racing" in flags
    assert fs.needs_review(standings, late) == []


def test_excluded_boat_is_left_out_of_results_and_dnfs():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411", racing="not_racing"),
                          crossing(5, sail="USA 1274")], DAY, "19:00:00")
    fs.rescore_day(s, DAY, RULES)
    race = s.get_race(DAY)
    race["excluded"] = ["USA 1411"]
    race["entries"] = ["USA 1411", "USA 1274"]  # the committee listed it too: exclusion wins
    s.put_race(DAY, race)
    standings, pending, late = fs.rescore_day(s, DAY, RULES)
    assert [r["boat_name"] for r in standings["Fast/Big"]] == ["Gust Buster"]
    statuses = {v["detected"]["sail_number"]: v["status"] for v in s.results.values()}
    assert statuses["USA 1411"] == "NOT_RACING"
    final = fs.build_final(race, fs.find_series(s.list_series(), DAY), standings, late,
                           s.roster(), RULES)
    assert [r["boat_name"] for r in final["results"]] == ["Gust Buster"]
    assert final["excluded"] == ["USA 1411"]


def test_dismissed_crossing_is_neither_scored_nor_pending():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, desc="unknown daysailer", conf="low")], DAY, "19:00:00")
    (doc_id,) = s.results
    s.results[doc_id]["dismissed"] = True
    standings, pending, late = fs.rescore_day(s, DAY, RULES)
    assert standings == {} and pending == [] and late == []
    assert s.results[doc_id]["status"] == "DISMISSED"


def test_final_records_why_each_boat_is_believed_to_have_raced():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411", jacket=True),
                          crossing(5, sail="USA 1274"), crossing(9, sail="USA 782")],
             DAY, "19:00:00")
    standings, _, late = fs.rescore_day(s, DAY, RULES)
    race = s.get_race(DAY)
    race["entries"] = ["USA 1274", "USA 5518"]
    race["confirmed"] = ["USA 782"]
    final = fs.build_final(race, fs.find_series(s.list_series(), DAY), standings, late,
                           s.roster(), RULES)
    ev = {r["boat_name"]: r["evidence"] for r in final["results"]}
    assert ev["Second Wind"] == ["finish", "life_jacket"]
    assert ev["Gust Buster"] == ["finish", "entry_list"]
    assert ev["Bad Decision"] == ["finish", "confirmed_by_reviewer"]
    assert ev["Lazy Daze"] == ["entry_list"]  # on the list, never finished


def test_page_says_when_no_start_list_was_recorded():
    series = {"id": "2025-summer", "name": "Beercans", "start_date": "2025-03-14",
              "end_date": "2025-09-26"}
    f = final_doc("2025-06-06", [row("A", "1", "Fast/Big", 1, 1000)])
    f["entries_recorded"] = False
    f["starts"] = {"Fast/Big": "18:50:00"}
    html = render_series_page(series, [f])
    assert "Start list: not recorded" in html
    assert "start list recorded for 0" in html


# -- adding a boat the video missed ----------------------------------------------------

def manual(s, sail, finish, **kw):
    boat = next(b for b in s.roster() if b["sail_number"] == sail)
    doc_id, doc = fs.build_manual_doc(DAY, boat, finish, **kw)
    s.put_crossing(doc_id, doc)
    return doc_id


def test_a_boat_added_by_hand_is_scored_like_any_other():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1274")], DAY, "19:00:00")
    manual(s, "USA 1411", "19:01:13.5", no_spinnaker=True)
    standings, pending, late = fs.rescore_day(s, DAY, RULES)
    mine = next(r for r in standings["Fast/Big"] if r["boat_name"] == "Second Wind")
    assert mine["elapsed_seconds"] == 673.5          # 19:01:13.5 - 18:50:00
    assert mine["credit_percent"] == 6.0             # 2% furling (roster) + 4% no spinnaker
    assert "added_by_hand" in mine["flags"] and "credit:no_spinnaker" in mine["flags"]
    assert mine["place"] == 2                         # the detected boat finished at 19:00:00


def test_added_boat_without_the_credit_gets_only_the_roster_credit():
    s = FakeStore()
    manual(s, "USA 1411", "19:01:13")
    standings, *_ = fs.rescore_day(s, DAY, RULES)
    assert standings["Fast/Big"][0]["credit_percent"] == 2.0


def test_added_finish_survives_reprocessing_a_clip_and_can_be_dismissed():
    s = FakeStore()
    doc_id = manual(s, "USA 1411", "19:01:13")
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1274")], DAY, "19:00:00")
    add_clip(s, "a.mp4", [crossing(1, sail="USA 1274")], DAY, "19:00:00")  # reprocessed
    assert doc_id in s.results
    s.results[doc_id]["dismissed"] = True
    standings, *_ = fs.rescore_day(s, DAY, RULES)
    assert [r["boat_name"] for r in standings["Fast/Big"]] == ["Gust Buster"]


def test_added_boat_is_recorded_in_the_final_with_its_evidence():
    s = FakeStore()
    manual(s, "USA 1411", "19:01:13")
    standings, _, late = fs.rescore_day(s, DAY, RULES)
    final = fs.build_final(s.get_race(DAY), fs.find_series(s.list_series(), DAY), standings,
                           late, s.roster(), RULES)
    assert "added_by_hand" in final["results"][0]["evidence"]


def test_a_second_finish_for_the_same_boat_is_set_aside():
    s = FakeStore()
    add_clip(s, "a.mp4", [crossing(0, sail="USA 1411")], DAY, "19:00:00")
    manual(s, "USA 1411", "19:05:00")
    _, pending, _ = fs.rescore_day(s, DAY, RULES)
    assert pending[0]["flags"][-1].startswith("duplicate_of")


def test_a_manual_time_before_the_start_is_not_scored():
    s = FakeStore()
    manual(s, "USA 1411", "18:49:00")
    standings, pending, _ = fs.rescore_day(s, DAY, RULES)
    assert standings == {} and pending[0]["flags"][-1].startswith("finished_before_start")
