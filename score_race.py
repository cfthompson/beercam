#!/usr/bin/env python3
"""BEERCAM scoring engine: crossings.json + roster.csv -> corrected-time standings.

Matching order per detected boat:
  1. sail number
  2. boat name
  3. visual description (hull AND sail color both mentioned, and only one roster
     boat fits)
Boats that cannot be matched are kept as PENDING_ID rows with their exact finish
time so a human can assign them later.

Season rules (TCF formula, credits, stacking) come from rules.json. Credits:
  roller_furling  - roster says the boat is eligible (not detected from video)
  no_spinnaker    - life jacket waved at the finish, in an eligible division
Credits are percentages off the TCF, so they shorten corrected time.

Example:
    python score_race.py crossings.json --roster roster.csv --rules rules.json
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

from beercam_common import format_clock, format_duration, parse_clock
from scoring_rules import Credit, Rules, base_tcf, combine_credits, corrected_seconds, load_rules


def norm_sail(value: str | None) -> str:
    """'USA 1274', 'usa-1274' and '1274' all become '1274'."""
    if not value:
        return ""
    s = re.sub(r"[^A-Z0-9]", "", value.upper())
    return re.sub(r"^[A-Z]{1,3}(?=\d)", "", s)


def norm_name(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def parse_yes_no(value: str, boat: str) -> bool:
    v = (value or "").strip().lower()
    if v in {"yes", "y", "true", "1"}:
        return True
    if v in {"no", "n", "false", "0"}:
        return False
    raise ValueError(f"roster: furling_credit_eligible for {boat!r} must be yes or no, got {value!r}")


def load_roster(path: str) -> list[dict]:
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["phrf"] = float(r["phrf"])
        r["furling_credit_eligible"] = parse_yes_no(r["furling_credit_eligible"], r["boat_name"])
    return rows


def match_boat(crossing: dict, roster: list[dict]) -> tuple[dict | None, str | None]:
    sail = norm_sail(crossing.get("sail_number"))
    if sail:
        for b in roster:
            if norm_sail(b["sail_number"]) == sail:
                return b, "sail_number"

    name = norm_name(crossing.get("boat_name"))
    if name:
        for b in roster:
            if norm_name(b["boat_name"]) == name:
                return b, "boat_name"

    desc = (crossing.get("visual_description") or "").lower()
    if desc:
        hits = [
            b for b in roster
            if re.search(rf"\b{re.escape(b['hull_color'].lower())}\b", desc)
            and re.search(rf"\b{re.escape(b['sail_color'].lower())}\b", desc)
        ]
        if len(hits) == 1:
            return hits[0], "visual"
    return None, None


def build_event(
    crossing: dict, race_start: float, video_start: float, source: str | None
) -> dict:
    """Attach finish clock time and elapsed seconds to one detected crossing.

    race_start and video_start are seconds since midnight.
    """
    finish = video_start + float(crossing["crossing_offset_seconds"])
    elapsed = (finish - race_start) % 86400  # tolerate midnight rollover
    return {
        **crossing,
        "source": source,
        "race_start": race_start,
        "finish_clock": finish,
        "elapsed_seconds": round(elapsed, 1),
    }


def load_crossings(paths: list[str], race_start_override: str | None) -> list[dict]:
    """Flatten crossing files into scored-ready events."""
    events = []
    for path in paths:
        data = json.loads(Path(path).read_text())
        race_start = parse_clock(race_start_override or data["race_start"])
        video_start = parse_clock(data["video_start"])
        for c in data["crossings"]:
            events.append(build_event(c, race_start, video_start, data.get("video")))
    events.sort(key=lambda e: e["finish_clock"])
    return events


def flags_for(event: dict, method: str | None) -> list[str]:
    flags = []
    if event.get("confidence") in {"low", "medium"}:
        flags.append(f"{event['confidence']}_confidence")
    if event.get("overlap_warning"):
        flags.append("overlap")
    if method == "visual":
        flags.append("visual_match_verify")
    return flags


def earned_credits(event: dict, boat: dict, rules: Rules) -> tuple[list[Credit], list[str]]:
    """Credits this boat earned on this crossing, plus review flags about them."""
    earned: list[Credit] = []
    flags: list[str] = []
    division = boat["division"]

    furling = rules.credits.get("roller_furling")
    if furling and furling.applies_to(division) and boat["furling_credit_eligible"]:
        earned.append(furling)  # roster only: the jib is often doused at the finish

    no_spin = rules.credits.get("no_spinnaker")
    if no_spin and event.get("life_jacket_waved") is True:
        if no_spin.applies_to(division):
            earned.append(no_spin)
        else:
            flags.append("life_jacket_ignored_division")

    # Only video-detected credits need a human check; the furling credit is roster-driven.
    flags += [f"credit:{c.key}" for c in earned if c.key == "no_spinnaker"]
    return earned, flags


def score(
    events: list[dict], roster: list[dict], rules: Rules
) -> tuple[dict[str, list[dict]], list[dict]]:
    matched: list[tuple[dict, dict, str]] = []
    pending: list[dict] = []

    def pending_row(e: dict, extra_flags: list[str] | None = None) -> dict:
        return {
            "status": "PENDING_ID",
            "finish_time": format_clock(e["finish_clock"]),
            "elapsed_seconds": e["elapsed_seconds"],
            "sail_number": e.get("sail_number"),
            "boat_name": e.get("boat_name"),
            "visual_description": e.get("visual_description"),
            "confidence": e.get("confidence"),
            "life_jacket_waved": e.get("life_jacket_waved"),
            "credit_notes": e.get("credit_notes"),
            "flags": flags_for(e, None) + (extra_flags or []),
            "source": e.get("source"),
            "event_id": e.get("event_id"),
        }

    first_seen: dict[str, dict] = {}
    for e in events:  # events are in finish order, so the first hit is the real finish
        boat, method = match_boat(e, roster)
        if boat is None:
            pending.append(pending_row(e))
        elif boat["boat_name"] in first_seen:
            pending.append(pending_row(e, [f"duplicate_of:{boat['boat_name']}"]))
        else:
            first_seen[boat["boat_name"]] = e
            matched.append((e, boat, method))

    standings: dict[str, list[dict]] = {}
    for e, boat, method in matched:
        earned, credit_flags = earned_credits(e, boat, rules)
        tcf = base_tcf(rules, boat["phrf"])
        credit_pct = combine_credits(rules, earned)
        corrected, effective = corrected_seconds(e["elapsed_seconds"], tcf, credit_pct)
        standings.setdefault(boat["division"], []).append({
            "boat_name": boat["boat_name"],
            "sail_number": boat["sail_number"],
            "division": boat["division"],
            "finish_time": format_clock(e["finish_clock"]),
            "elapsed_seconds": e["elapsed_seconds"],
            "phrf": boat["phrf"],
            "base_tcf": round(tcf, 5),
            "credits": [{"name": c.key, "percent": c.percent} for c in earned],
            "credit_percent": round(credit_pct, 4),
            "effective_tcf": round(effective, 5),
            "corrected_seconds": round(corrected, 1),
            "match_method": method,
            "confidence": e.get("confidence"),
            "credit_notes": e.get("credit_notes"),
            "flags": flags_for(e, method) + credit_flags,
            "source": e.get("source"),
            "event_id": e.get("event_id"),
        })
    for rows in standings.values():
        rows.sort(key=lambda r: r["corrected_seconds"])
        for i, r in enumerate(rows, 1):
            r["place"] = i
    return dict(sorted(standings.items())), pending


def credit_label(row: dict, rules: Rules) -> str:
    if not row["credits"]:
        return "-"
    codes = "+".join(rules.credits[c["name"]].short for c in row["credits"])
    return f"-{row['credit_percent']:g}% {codes}"


def signal_label(row: dict) -> str:
    """Credit signals seen on an unidentified boat, to apply once it is identified."""
    bits = []
    if row.get("life_jacket_waved"):
        bits.append("NS")
    return "+".join(bits) or "-"


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h)
              for i, h in enumerate(headers)]
    line = "  ".join("-" * w for w in widths)
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print(line)
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)))


def print_results(standings: dict, pending: list[dict], rules: Rules) -> None:
    for division, rows in standings.items():
        print(f"\n=== {division} ===")
        print_table(
            ["Pl", "Boat", "Sail #", "Finish", "Elapsed", "TCF", "Credit", "Corrected",
             "Match", "Flags"],
            [[str(r["place"]), r["boat_name"], r["sail_number"], r["finish_time"],
              format_duration(r["elapsed_seconds"]), f"{r['base_tcf']:.4f}",
              credit_label(r, rules), format_duration(r["corrected_seconds"]),
              r["match_method"], ",".join(r["flags"])] for r in rows],
        )
    if pending:
        print("\n=== PENDING_ID ===")
        print_table(
            ["Status", "Finish", "Elapsed", "Sail #", "Name", "Signals", "Description", "Flags"],
            [[r["status"], r["finish_time"], format_duration(r["elapsed_seconds"]),
              r["sail_number"] or "?", r["boat_name"] or "?", signal_label(r),
              (r["visual_description"] or "")[:50], ",".join(r["flags"])] for r in pending],
        )
    if not standings and not pending:
        print("No crossings found.")


def main() -> int:
    p = argparse.ArgumentParser(description="Score a race from detected finish crossings.")
    p.add_argument("crossings", nargs="+", help="one or more crossings.json files")
    p.add_argument("--roster", default="roster.csv")
    p.add_argument("--rules", default="rules.json", help="season scoring rules")
    p.add_argument("--out", default="results.json")
    p.add_argument("--race-start", metavar="HH:MM:SS",
                   help="override the race start stored in the crossing files")
    args = p.parse_args()

    rules = load_rules(args.rules)
    try:
        roster = load_roster(args.roster)
    except ValueError as e:
        sys.exit(str(e))
    events = load_crossings(args.crossings, args.race_start)
    standings, pending = score(events, roster, rules)

    print_results(standings, pending, rules)

    Path(args.out).write_text(json.dumps({
        "season": rules.season,
        "scoring_method": rules.method,
        "credit_stacking": rules.stacking,
        "standings": standings,
        "pending_id": pending,
    }, indent=2) + "\n")
    print(f"\nSaved {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
