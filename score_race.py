#!/usr/bin/env python3
"""BEERCAM scoring engine: crossings.json + roster.csv -> corrected-time standings.

Matching order per detected boat:
  1. sail number
  2. boat name
  3. visual description (hull AND sail color both mentioned, and only one roster
     boat fits)
Boats that cannot be matched are kept as PENDING_ID rows with their exact finish
time so a human can assign them later.

Season rules (TCF formula, credits, stacking, divisions, start times, cutoff) come from
rules.json. A boat's division is worked out from its LOA, PHRF and multihull flag, and
each division starts at its own time. Credits:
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


def parse_yes_no(value: str, boat: str, field: str = "furling_credit_eligible") -> bool:
    v = (value or "").strip().lower()
    if v in {"yes", "y", "true", "1"}:
        return True
    if v in {"no", "n", "false", "0"}:
        return False
    raise ValueError(f"roster: {field} for {boat!r} must be yes or no, got {value!r}")


def load_roster(path: str) -> list[dict]:
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["phrf"] = float(r["phrf"])
        r["loa_ft"] = float(r["loa_ft"])
        r["multihull"] = parse_yes_no(r["multihull"], r["boat_name"], "multihull")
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


def build_event(crossing: dict, video_start: float, source: str | None) -> dict:
    """Attach the wall-clock finish time (seconds since midnight) to one crossing."""
    return {
        **crossing,
        "source": source,
        "finish_clock": video_start + float(crossing["crossing_offset_seconds"]),
    }


def load_crossings(paths: list[str]) -> list[dict]:
    """Flatten crossing files into events, in finish order."""
    events = []
    for path in paths:
        data = json.loads(Path(path).read_text())
        video_start = parse_clock(data["video_start"])
        for c in data["crossings"]:
            events.append(build_event(c, video_start, data.get("video")))
    events.sort(key=lambda e: e["finish_clock"])
    return events


def flags_for(event: dict, method: str | None) -> list[str]:
    flags = []
    if event.get("confidence") in {"low", "medium"}:
        flags.append(f"{event['confidence']}_confidence")
    if event.get("overlap_warning"):
        flags.append("overlap")
    if event.get("added_by_hand"):
        flags.append("added_by_hand")
    if event.get("racing_status") == "not_racing" and not event.get("life_jacket_waved"):
        flags.append("possible_non_racer")
    if method == "visual":
        flags.append("visual_match_verify")
    return flags


def earned_credits(
    event: dict, boat: dict, rules: Rules, division: str
) -> tuple[list[Credit], list[str]]:
    """Credits this boat earned on this crossing, plus review flags about them."""
    earned: list[Credit] = []
    flags: list[str] = []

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
    events: list[dict],
    roster: list[dict],
    rules: Rules,
    kind: str,
    starts: dict[str, float],
    cutoff: float | None,
) -> tuple[dict[str, list[dict]], list[dict], list[dict]]:
    """Score finish events for one race.

    kind is the series type (summer, winter). starts maps each division to its start
    time, and cutoff is the time after which a finish no longer counts (both in seconds
    since midnight). Returns (standings by division, PENDING_ID rows, after-cutoff rows).
    """
    matched: list[tuple[dict, dict, str, str, float]] = []
    pending: list[dict] = []
    late: list[dict] = []

    def pending_row(e: dict, extra_flags: list[str] | None = None) -> dict:
        elapsed = {d: round(e["finish_clock"] - t, 1) for d, t in starts.items()}
        return {
            "status": "PENDING_ID",
            "finish_time": format_clock(e["finish_clock"]),
            "elapsed_by_division": {d: (v if v >= 0 else None) for d, v in elapsed.items()},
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
    for e in events:  # finish order, so the first hit is the real finish
        boat, method = match_boat(e, roster)
        if boat is None:
            pending.append(pending_row(e))
            continue
        if boat["boat_name"] in first_seen:
            pending.append(pending_row(e, [f"duplicate_of:{boat['boat_name']}"]))
            continue
        division = rules.division_for(kind, boat)
        if division not in starts:
            raise ValueError(f"no start time for division {division!r}")
        elapsed = round(e["finish_clock"] - starts[division], 1)
        if elapsed < 0:
            pending.append(pending_row(e, [f"finished_before_start:{boat['boat_name']}"]))
            continue
        first_seen[boat["boat_name"]] = e
        if cutoff is not None and e["finish_clock"] > cutoff:
            late.append({
                "status": "AFTER_CUTOFF",
                "boat_name": boat["boat_name"],
                "sail_number": boat["sail_number"],
                "division": division,
                "finish_time": format_clock(e["finish_clock"]),
                "elapsed_seconds": elapsed,
                "match_method": method,
                "flags": flags_for(e, method) + ["after_cutoff"],
                "source": e.get("source"),
                "event_id": e.get("event_id"),
            })
            continue
        matched.append((e, boat, method, division, elapsed))

    standings: dict[str, list[dict]] = {}
    for e, boat, method, division, elapsed in matched:
        earned, credit_flags = earned_credits(e, boat, rules, division)
        tcf = base_tcf(rules, boat["phrf"])
        credit_pct = combine_credits(rules, earned)
        corrected, effective = corrected_seconds(elapsed, tcf, credit_pct)
        standings.setdefault(division, []).append({
            "boat_name": boat["boat_name"],
            "sail_number": boat["sail_number"],
            "division": division,
            "finish_time": format_clock(e["finish_clock"]),
            "elapsed_seconds": elapsed,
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
    return dict(sorted(standings.items())), pending, late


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


def print_results(
    standings: dict, pending: list[dict], late: list[dict], rules: Rules
) -> None:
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
            ["Status", "Finish", "Sail #", "Name", "Signals", "Description", "Flags", "Event"],
            [[r["status"], r["finish_time"],
              r["sail_number"] or "?", r["boat_name"] or "?", signal_label(r),
              (r["visual_description"] or "")[:50], ",".join(r["flags"]),
              r.get("event_id") or "-"] for r in pending],
        )
    if late:
        print("\n=== AFTER CUTOFF (DNF) ===")
        print_table(
            ["Boat", "Sail #", "Division", "Finish", "Elapsed", "Flags"],
            [[r["boat_name"], r["sail_number"], r["division"], r["finish_time"],
              format_duration(r["elapsed_seconds"]), ",".join(r["flags"])] for r in late],
        )
    if not standings and not pending and not late:
        print("No crossings found.")


def main() -> int:
    p = argparse.ArgumentParser(description="Score a race from detected finish crossings.")
    p.add_argument("crossings", nargs="+", help="one or more crossings.json files")
    p.add_argument("--roster", default="roster.csv")
    p.add_argument("--rules", default="rules.json", help="season scoring rules")
    p.add_argument("--kind", default="summer", help="series type in rules.json (default summer)")
    p.add_argument("--start", action="append", default=[], metavar="DIVISION=HH:MM:SS",
                   help="override a division's start time (repeatable), e.g. --start Fast/Big=19:05:00")
    p.add_argument("--cutoff", metavar="HH:MM:SS", help="override the finish cutoff time")
    p.add_argument("--out", default="results.json")
    args = p.parse_args()

    rules = load_rules(args.rules)
    if args.kind not in rules.series_types:
        p.error(f"unknown --kind {args.kind!r}; choose from {sorted(rules.series_types)}")
    st = rules.series_types[args.kind]
    starts = dict(st.default_starts)
    try:
        for item in args.start:
            name, _, t = item.rpartition("=")
            if name not in starts:
                p.error(f"unknown division {name!r}; choose from {sorted(starts)}")
            starts[name] = parse_clock(t)
        cutoff = parse_clock(args.cutoff) if args.cutoff else st.cutoff
        roster = load_roster(args.roster)
    except ValueError as e:
        sys.exit(str(e))

    events = load_crossings(args.crossings)
    standings, pending, late = score(events, roster, rules, args.kind, starts, cutoff)
    print_results(standings, pending, late, rules)

    Path(args.out).write_text(json.dumps({
        "season": rules.season,
        "series_kind": args.kind,
        "starts": {d: format_clock(t, 0) for d, t in starts.items()},
        "cutoff": format_clock(cutoff, 0),
        "scoring_method": rules.method,
        "credit_stacking": rules.stacking,
        "standings": standings,
        "pending_id": pending,
        "after_cutoff": late,
    }, indent=2) + "\n")
    print(f"\nSaved {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
