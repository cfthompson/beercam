"""Series standings and statistics from finalized races. Pure functions, no I/O.

Input is a list of "final" race documents, as built by firestore_store.build_final:

    {"race_date": "2025-06-13", "series_id": "2025-summer", "results": [
        {"boat_name", "sail_number", "division", "status": "FINISHED" | "DNF",
         "place", "elapsed_seconds", "corrected_seconds", "credits": [{"name", ...}], ...}]}

Standings rank boats by number of first-place finishes in a division. Boats with the
same number of firsts share a rank (both are winners). Within a shared rank, boats are
listed by seconds, then thirds, then name, which only affects display order.
"""

from __future__ import annotations

from collections import defaultdict


def _longest_run(all_dates: list[str], entered: set[str]) -> int:
    best = run = 0
    for d in all_dates:
        run = run + 1 if d in entered else 0
        best = max(best, run)
    return best


def compute_series(finals: list[dict]) -> dict:
    finals = sorted(finals, key=lambda f: f["race_date"])
    all_dates = [f["race_date"] for f in finals]

    boats: dict[tuple[str, str], dict] = {}
    entered_dates: dict[str, set[str]] = defaultdict(set)  # sail number -> race dates
    races: list[dict] = []
    closest: dict | None = None
    largest: dict | None = None
    total_entries = 0

    for f in finals:
        by_div: dict[str, list[dict]] = defaultdict(list)
        for r in f["results"]:
            by_div[r["division"]].append(r)

        race = {"date": f["race_date"], "divisions": {}}
        for div, rows in sorted(by_div.items()):
            finishers = sorted((r for r in rows if r["status"] == "FINISHED"),
                               key=lambda r: r["place"])
            winner_c = finishers[0]["corrected_seconds"] if finishers else None
            race["divisions"][div] = {
                "entered": len(rows),
                "finished": len(finishers),
                "winners": [r["boat_name"] for r in finishers if r["place"] == 1],
            }
            total_entries += len(rows)
            if largest is None or len(rows) > largest["entries"]:
                largest = {"date": f["race_date"], "division": div, "entries": len(rows)}

            if len(finishers) >= 2:
                gap = finishers[1]["corrected_seconds"] - finishers[0]["corrected_seconds"]
                if closest is None or gap < closest["margin_seconds"]:
                    closest = {
                        "date": f["race_date"], "division": div,
                        "margin_seconds": round(gap, 1),
                        "first": finishers[0]["boat_name"], "second": finishers[1]["boat_name"],
                    }

            for r in rows:
                key = (div, r["sail_number"])
                b = boats.setdefault(key, {
                    "boat_name": r["boat_name"], "sail_number": r["sail_number"],
                    "division": div, "entered": 0, "finished": 0, "dnf": 0,
                    "places": [], "margins": [], "no_spinnaker_races": 0,
                    "furling_credit_races": 0,
                })
                b["boat_name"] = r["boat_name"]  # latest name wins
                b["entered"] += 1
                entered_dates[r["sail_number"]].add(f["race_date"])
                if r["status"] == "FINISHED":
                    b["finished"] += 1
                    b["places"].append(r["place"])
                    if winner_c:
                        b["margins"].append(
                            (r["corrected_seconds"] - winner_c) / winner_c * 100)
                    names = {c["name"] for c in r.get("credits", [])}
                    b["no_spinnaker_races"] += "no_spinnaker" in names
                    b["furling_credit_races"] += "roller_furling" in names
                else:
                    b["dnf"] += 1
        races.append(race)

    divisions: dict[str, list[dict]] = defaultdict(list)
    for (div, sail), b in boats.items():
        places = b["places"]
        divisions[div].append({
            "boat_name": b["boat_name"],
            "sail_number": sail,
            "entered": b["entered"],
            "finished": b["finished"],
            "dnf": b["dnf"],
            "finish_rate": round(b["finished"] / b["entered"], 3),
            "firsts": places.count(1),
            "seconds": places.count(2),
            "thirds": places.count(3),
            "podiums": sum(1 for p in places if p <= 3),
            "best_place": min(places) if places else None,
            "avg_place": round(sum(places) / len(places), 2) if places else None,
            "avg_pct_behind_winner": round(sum(b["margins"]) / len(b["margins"]), 2)
            if b["margins"] else None,
            "no_spinnaker_races": b["no_spinnaker_races"],
            "furling_credit_races": b["furling_credit_races"],
            "longest_streak": _longest_run(all_dates, entered_dates[sail]),
        })

    ranked: dict[str, list[dict]] = {}
    for div, rows in sorted(divisions.items()):
        rows.sort(key=lambda r: (-r["firsts"], -r["seconds"], -r["thirds"],
                                 r["boat_name"].lower()))
        for r in rows:
            r["rank"] = 1 + sum(1 for o in rows if o["firsts"] > r["firsts"])
            r["tied"] = sum(1 for o in rows if o["firsts"] == r["firsts"]) > 1
        ranked[div] = rows

    wins = defaultdict(int)
    for rows in ranked.values():
        for r in rows:
            wins[(r["boat_name"], r["sail_number"])] += r["firsts"]
    top = max(wins.values(), default=0)

    return {
        "races": races,
        "divisions": ranked,
        "summary": {
            "races_held": len(finals),
            "races_with_start_list": sum(1 for f in finals if f.get("entries_recorded")),
            "total_entries": total_entries,
            "avg_entries_per_race": round(total_entries / len(finals), 1) if finals else 0,
            "unique_boats": len(entered_dates),
            "largest_fleet": largest,
            "closest_finish": closest,
            "most_wins": {"wins": top, "boats": sorted(n for (n, _), w in wins.items() if w == top)}
            if top else None,
        },
    }
