#!/usr/bin/env python3
"""BEERCAM admin tool: the roster, series, race details, finalizing and the public page.

Setup (once a year, and when the fleet changes)
    seed-roster [roster.csv] [--prune]       upload the fleet
    add-series ID --kind summer|winter --start YYYY-MM-DD --end YYYY-MM-DD [--name NAME]
    list-series

Each race (the date defaults to today, local time)
    set-entries [--date D] "USA 1274" "USA 1411" ...   boats the committee says started
    set-entries [--date D] --file entries.txt          one sail number per line
    set-entries [--date D] --add "USA 1301"            add to the list instead of replacing it
    parse-entries [--date D] FILE [--add] [--yes]      read a voice memo, photo or text file
    parse-entries [--date D] --text "..." [--add]      read pasted text
    review [--date D] [--out DIR] [--all]              page of stills for crossings to check
    add-finish [--date D] "USA 1274" 19:01:13 [--no-spinnaker] [--note TEXT]
                                                       add a boat the video missed
    exclude [--date D] [--undo] "USA 1274"             this boat was not racing: leave it out
    confirm [--date D] [--undo] "USA 1274"             a reviewer confirms this boat was racing
    dismiss [--date D] [--undo] EVENT_ID               this crossing does not count (unidentified)
    set-start [--date D] [--division NAME] HH:MM:SS     postponement or changed start
    set-cutoff [--date D] HH:MM:SS
    show-race [--date D]
    standings [--date D]                               rescore and print the live result
    finalize [--date D] [--no-entries] [--drop-pending] [--publish]
    reopen [--date D]                                  undo a finalize

Series
    series-standings SERIES_ID                         standings and stats in the terminal
    publish [--out DIR]                                write the public pages (or upload them)

Other
    reset-clip CLIP_NAME                               let a failed clip be processed again

Uses Application Default Credentials and GOOGLE_CLOUD_PROJECT (from .env).
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from beercam_common import format_clock, format_duration, parse_clock
from firestore_store import (
    Store,
    build_final,
    build_manual_doc,
    check_series,
    clip_id_for,
    ensure_race,
    find_series,
    needs_review,
    rescore_day,
    resolve_entries,
)
from review_frames import OFFSETS, extract_frames, select_for_review, write_review
from score_race import load_roster, norm_sail, print_results, print_table
from scoring_rules import Rules, load_rules
from series_stats import compute_series
from standings_page import render_index, render_series_page
from start_list import extract_start_list, message_kind, resolve_mentions


def today() -> str:
    return date.today().isoformat()


def need_race(store: Store, race_date: str, rules: Rules) -> dict:
    race = ensure_race(store, race_date, rules)
    if race is None:
        sys.exit(f"No series covers {race_date}. Add one first: "
                 "python admin.py add-series ID --kind summer --start ... --end ...")
    return race


def print_race(race: dict) -> None:
    print(f"Race {race['race_date']}  series {race['series_id']} ({race['kind']})  "
          f"status {race['status']}")
    for div, t in sorted(race["starts"].items()):
        print(f"  start  {div}: {t}")
    print(f"  cutoff {race.get('cutoff')}")
    entries = race.get("entries")
    print("  entries: not recorded" if entries is None
          else f"  entries ({len(entries)}): {', '.join(entries)}")
    src = race.get("entries_source")
    if src:
        print(f"  entries came from {src.get('kind')} {src.get('file') or ''} "
              f"({src.get('parsed_at', '')[:16]})")
        if src.get("notes"):
            print(f"  notes from the message: {src['notes']}")
    for label, key in (("excluded (not racing)", "excluded"), ("confirmed racing", "confirmed")):
        if race.get(key):
            print(f"  {label}: {', '.join(race[key])}")


def locate_clip(clip_uri: str, clips_dir: str, tmp: str) -> str | None:
    """A local path for a clip: from clips_dir if present, otherwise downloaded from GCS."""
    name = clip_uri.rsplit("/", 1)[-1]
    local = Path(clips_dir) / name
    if local.is_file():
        return str(local)
    if not clip_uri.startswith("gs://"):
        return None
    from google.cloud import storage

    bucket, _, obj = clip_uri[5:].partition("/")
    target = Path(tmp) / name
    try:
        storage.Client(project=os.environ["GOOGLE_CLOUD_PROJECT"]).bucket(bucket).blob(
            obj).download_to_filename(str(target))
    except Exception as e:  # noqa: BLE001 - report and carry on without frames
        print(f"  could not download {clip_uri}: {e}", file=sys.stderr)
        return None
    return str(target)


def build_site(store: Store) -> dict[str, str]:
    """Render every page. Returns {path in site: html}."""
    pairs = [(s, store.finals_for_series(s["id"])) for s in store.list_series()]
    pages = {"index.html": render_index(pairs)}
    for s, finals in pairs:
        pages[f"series/{s['id']}.html"] = render_series_page(s, finals)
    return pages


def publish(store: Store, out: str | None) -> None:
    pages = build_site(store)
    if out:
        for path, html in pages.items():
            target = Path(out) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(html)
        print(f"Wrote {len(pages)} page(s) to {out}/")
        return
    import os

    bucket_name = os.getenv("SITE_BUCKET")
    if not bucket_name:
        sys.exit("Set SITE_BUCKET in .env (terraform output site_bucket_name), or use --out DIR.")
    from google.cloud import storage

    bucket = storage.Client(project=os.environ["GOOGLE_CLOUD_PROJECT"]).bucket(bucket_name)
    for path, html in pages.items():
        blob = bucket.blob(path)
        blob.cache_control = "public, max-age=60"
        blob.upload_from_string(html, content_type="text/html; charset=utf-8")
    print(f"Published {len(pages)} page(s): https://storage.googleapis.com/{bucket_name}/index.html")


def print_series(series_id: str, finals: list[dict]) -> None:
    stats = compute_series(finals)
    s = stats["summary"]
    print(f"{series_id}: {s['races_held']} race(s), {s['avg_entries_per_race']} boats per race "
          f"on average, {s['unique_boats']} different boats")
    for div, rows in stats["divisions"].items():
        print(f"\n=== {div} ===")
        print_table(
            ["Rank", "Boat", "Sail #", "1st", "2nd", "3rd", "Ent", "Fin", "DNF", "Fin%",
             "Avg pl", "Avg %back", "Streak"],
            [[("T" if r["tied"] and r["firsts"] else "") + str(r["rank"]), r["boat_name"],
              r["sail_number"], str(r["firsts"]), str(r["seconds"]), str(r["thirds"]),
              str(r["entered"]), str(r["finished"]), str(r["dnf"]),
              f"{r['finish_rate'] * 100:.0f}%",
              "-" if r["avg_place"] is None else f"{r['avg_place']:.1f}",
              "-" if r["avg_pct_behind_winner"] is None else f"{r['avg_pct_behind_winner']:.1f}",
              str(r["longest_streak"])] for r in rows],
        )
    if s["closest_finish"]:
        c = s["closest_finish"]
        print(f"\nClosest finish: {c['margin_seconds']:g} s, {c['first']} over {c['second']} "
              f"({c['division']}, {c['date']})")
    if s["most_wins"]:
        print(f"Most wins: {', '.join(s['most_wins']['boats'])} ({s['most_wins']['wins']})")


def main() -> int:
    load_dotenv()
    p = argparse.ArgumentParser(description="BEERCAM admin tool", epilog=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rules", default="rules.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    def with_date(sp):
        sp.add_argument("--date", default=today(), help="race date YYYY-MM-DD (default today)")
        return sp

    s = sub.add_parser("seed-roster")
    s.add_argument("csv", nargs="?", default="roster.csv")
    s.add_argument("--prune", action="store_true", help="delete boats that are not in the CSV")

    s = sub.add_parser("add-series")
    s.add_argument("series_id")
    s.add_argument("--kind", required=True)
    s.add_argument("--start", required=True, metavar="YYYY-MM-DD")
    s.add_argument("--end", required=True, metavar="YYYY-MM-DD")
    s.add_argument("--name", help="default: the title from rules.json plus the year")

    sub.add_parser("list-series")

    s = with_date(sub.add_parser("set-entries"))
    s.add_argument("sails", nargs="*", help="sail numbers, one argument each")
    s.add_argument("--file", help="text file with one sail number per line")
    s.add_argument("--clear", action="store_true", help="forget the entry list")
    s.add_argument("--add", action="store_true", help="add to the existing list")

    s = with_date(sub.add_parser("parse-entries"))
    s.add_argument("file", nargs="?", help="voice memo, photo or text file")
    s.add_argument("--text", help="pasted text instead of a file")
    s.add_argument("--add", action="store_true", help="add to the existing list")
    s.add_argument("--yes", action="store_true", help="save without asking")

    s = with_date(sub.add_parser("review"))
    s.add_argument("--out", default="review", help="folder for the page and stills")
    s.add_argument("--clips-dir", default="clips", help="local clips to use before downloading")
    s.add_argument("--all", action="store_true", help="every crossing, not just flagged ones")

    s = with_date(sub.add_parser("add-finish"))
    s.add_argument("sail", help="sail number of the boat the video missed")
    s.add_argument("finish", metavar="HH:MM:SS", help="finish time on the clock, seconds optional decimals")
    s.add_argument("--no-spinnaker", action="store_true", help="the boat waved a life jacket")
    s.add_argument("--note", help="why it was added (shown in the results notes)")

    for name in ("exclude", "confirm"):
        s = with_date(sub.add_parser(name))
        s.add_argument("sail", help="sail number")
        s.add_argument("--undo", action="store_true")

    s = with_date(sub.add_parser("dismiss"))
    s.add_argument("event_id", help="the Event column of a PENDING_ID row")
    s.add_argument("--undo", action="store_true")

    s = with_date(sub.add_parser("set-start"))
    s.add_argument("start", metavar="HH:MM:SS")
    s.add_argument("--division", help="required when the series has more than one division")

    s = with_date(sub.add_parser("set-cutoff"))
    s.add_argument("cutoff", metavar="HH:MM:SS")

    with_date(sub.add_parser("show-race"))
    with_date(sub.add_parser("standings"))

    s = with_date(sub.add_parser("finalize"))
    s.add_argument("--no-entries", action="store_true",
                   help="no entry list: count only boats that finished as having entered")
    s.add_argument("--drop-pending", action="store_true",
                   help="finalize even though some finishers are still unidentified")
    s.add_argument("--publish", action="store_true", help="update the public page afterwards")

    with_date(sub.add_parser("reopen"))

    s = sub.add_parser("series-standings")
    s.add_argument("series_id")

    s = sub.add_parser("publish")
    s.add_argument("--out", help="write the pages to this directory instead of uploading")

    s = sub.add_parser("reset-clip")
    s.add_argument("clip_name")

    args = p.parse_args()
    store = Store()

    if args.cmd == "seed-roster":
        try:
            rows = load_roster(args.csv)
        except ValueError as e:
            sys.exit(str(e))
        count, removed = store.seed_roster(rows, prune=args.prune)
        print(f"Wrote {count} boat(s) to roster.")
        if removed:
            print(f"Removed {len(removed)} not in the CSV: {', '.join(removed)}")
        return 0

    if args.cmd == "reset-clip":
        existed = store.reset_clip(clip_id_for(args.clip_name))
        print("Reset." if existed else "No ledger entry for that clip.")
        print("Re-trigger it by rewriting the object: "
              f"gcloud storage cp gs://BUCKET/{args.clip_name} gs://BUCKET/{args.clip_name}")
        return 0

    rules = load_rules(args.rules)

    if args.cmd == "add-series":
        if args.kind not in rules.series_types:
            sys.exit(f"Unknown kind {args.kind!r}; choose from {sorted(rules.series_types)}")
        try:
            date.fromisoformat(args.start)
            date.fromisoformat(args.end)
            name = args.name or f"{rules.series_types[args.kind].title} {args.start[:4]}"
            new = {"id": args.series_id, "kind": args.kind, "name": name,
                   "start_date": args.start, "end_date": args.end}
            check_series(store.list_series(), new)
        except ValueError as e:
            sys.exit(str(e))
        store.put_series(args.series_id, {k: v for k, v in new.items() if k != "id"})
        print(f"Saved series {args.series_id}: {name}, {args.start} to {args.end}")
        return 0

    if args.cmd == "list-series":
        for s in sorted(store.list_series(), key=lambda s: s["start_date"]):
            print(f"{s['id']:<16} {s['kind']:<7} {s['start_date']} to {s['end_date']}  {s['name']}")
        return 0

    if args.cmd == "series-standings":
        print_series(args.series_id, store.finals_for_series(args.series_id))
        return 0

    if args.cmd == "publish":
        publish(store, args.out)
        return 0

    race_date = args.date
    race = need_race(store, race_date, rules)

    if args.cmd == "show-race":
        print_race(race)
        return 0

    if args.cmd == "set-entries":
        if args.clear:
            race["entries"] = None
        else:
            sails = list(args.sails)
            if args.file:
                sails += [ln.strip() for ln in Path(args.file).read_text().splitlines()
                          if ln.strip() and not ln.strip().startswith("#")]
            if not sails:
                sys.exit("Give sail numbers, --file, or --clear.")
            resolved, unknown = resolve_entries(store.roster(), sails)
            if unknown:
                sys.exit("Not in the roster, so nothing was saved: " + ", ".join(unknown) +
                         "\nAdd them to roster.csv and run seed-roster, then try again.")
            if args.add:
                resolved = list(dict.fromkeys((race.get("entries") or []) + resolved))
            race["entries"] = resolved
        store.put_race(race_date, race)
        print_race(race)
        return 0

    if args.cmd == "parse-entries":
        from analyze_finish import DEFAULT_MODEL, AnalysisError, make_client

        path = Path(args.file) if args.file else None
        if (path is None) == (args.text is None):
            sys.exit("Give a file, or --text, but not both.")
        roster = store.roster()
        try:
            client, _ = make_client()
            reading = extract_start_list(client, os.getenv("GEMINI_MODEL", DEFAULT_MODEL),
                                         roster, path, args.text)
        except (AnalysisError, ValueError) as e:
            sys.exit(str(e))
        matches, unresolved = resolve_mentions(reading.starters, roster)

        print(f"\nHeard {len(reading.starters)} boat(s) for {race_date}.")
        if matches:
            print_table(["Boat", "Sail #", "Heard as", "Matched by", "Confidence"],
                        [[m.boat_name, m.sail_number, m.as_heard, m.method, m.confidence]
                         for m in matches])
        if unresolved:
            print("\nNeeds a person (not saved):")
            print_table(["Heard as", "Name", "Number", "Confidence", "Why"],
                        [[u.as_heard, u.boat_name or "-", u.sail_number or "-", u.confidence,
                          u.reason] for u in unresolved])
            print("Add missing boats to roster.csv and run seed-roster, then `set-entries --add`.")
        if reading.other_notes:
            print(f"\nOther things said: {reading.other_notes}")
        if not matches:
            sys.exit("\nNo boats could be matched, so nothing was saved.")

        sails = [m.sail_number for m in matches]
        merged = list(dict.fromkeys((race.get("entries") or []) + sails)) if args.add else sails
        replacing = race.get("entries") is not None and not args.add
        if not args.yes:
            if not sys.stdin.isatty():
                sys.exit("\nNot saved: run this in a terminal to confirm, or add --yes.")
            q = (f"\nSave {len(merged)} boat(s) as the start list"
                 f"{' (replacing the existing list)' if replacing else ''}? [y/N] ")
            if input(q).strip().lower() not in {"y", "yes"}:
                sys.exit("Not saved.")
        race["entries"] = merged
        race["entries_source"] = {
            "kind": message_kind(path), "file": path.name if path else None,
            "parsed_at": datetime.now(timezone.utc).isoformat(),
            "mentions": len(reading.starters), "unresolved": len(unresolved),
            "notes": reading.other_notes,
        }
        store.put_race(race_date, race)
        print_race(race)
        return 0

    if args.cmd == "review":
        rescore_day(store, race_date, rules)
        items = select_for_review(store.crossings_for_date(race_date), args.all)
        frames: dict[str, list] = {}
        with tempfile.TemporaryDirectory() as tmp:
            by_clip: dict[str, list[dict]] = {}
            for d in items:
                by_clip.setdefault(d["clip_uri"], []).append(d)
            for uri, group in by_clip.items():
                video = locate_clip(uri, args.clips_dir, tmp)
                if video is None:
                    continue
                for d in group:
                    base = float(d["detected"]["crossing_offset_seconds"])
                    frames[d["id"]] = extract_frames(video, [base + dt for _, dt in OFFSETS])
            index = write_review(race_date, items, frames, Path(args.out))
        print(f"{len(items)} crossing(s) to review. Open {index}")
        print("This page shows stills from private clips. Do not publish it.")
        return 0

    if args.cmd == "add-finish":
        resolved, unknown = resolve_entries(store.roster(), [args.sail])
        if unknown:
            sys.exit(f"{args.sail} is not in the roster. Add it to roster.csv and run seed-roster.")
        boat = next(b for b in store.roster() if b["sail_number"] == resolved[0])
        try:
            doc_id, doc = build_manual_doc(race_date, boat, args.finish, args.no_spinnaker, args.note)
        except ValueError as e:
            sys.exit(str(e))
        key = norm_sail(boat["sail_number"])
        for d in store.crossings_for_date(race_date):
            same = norm_sail(d.get("matched_sail") or (d.get("detected") or {}).get("sail_number") or "") == key
            if same and not d.get("dismissed") and d["id"] != doc_id:
                print(f"Warning: {boat['boat_name']} already has a crossing at {d['finish_time']} "
                      f"({d['status']}). A boat finishes once, so the later one will be set aside as "
                      f"a duplicate. If the earlier one is wrong, run: "
                      f"python admin.py dismiss --date {race_date} {d['id']}", file=sys.stderr)
        store.put_crossing(doc_id, doc)
        print(f"Added {boat['boat_name']} finishing at {format_clock(doc['finish_clock'])}"
              f"{' with the no-spinnaker credit' if args.no_spinnaker else ''}. Event {doc_id}")
        standings, pending, late = rescore_day(store, race_date, rules)
        print_results(standings, pending, late, rules)
        return 0

    if args.cmd in {"exclude", "confirm", "dismiss"}:
        if args.cmd == "dismiss":
            try:
                store.set_dismissed(args.event_id, not args.undo)
            except ValueError as e:
                sys.exit(str(e))
        else:
            resolved, unknown = resolve_entries(store.roster(), [args.sail])
            if unknown:
                sys.exit(f"{args.sail} is not in the roster.")
            key = "excluded" if args.cmd == "exclude" else "confirmed"
            current = list(race.get(key) or [])
            if args.undo:
                current = [x for x in current if x != resolved[0]]
            elif resolved[0] not in current:
                current.append(resolved[0])
            race[key] = current
            if args.cmd == "exclude" and not args.undo and resolved[0] in (race.get("confirmed") or []):
                race["confirmed"] = [x for x in race["confirmed"] if x != resolved[0]]
            store.put_race(race_date, race)
        print_race(race)
        standings, pending, late = rescore_day(store, race_date, rules)
        print_results(standings, pending, late, rules)
        return 0

    if args.cmd in {"set-start", "set-cutoff"}:
        try:
            if args.cmd == "set-cutoff":
                race["cutoff"] = format_clock(parse_clock(args.cutoff), 0)
            else:
                divisions = sorted(race["starts"])
                division = args.division or (divisions[0] if len(divisions) == 1 else None)
                if division not in race["starts"]:
                    sys.exit(f"Give --division, one of: {', '.join(divisions)}")
                race["starts"][division] = format_clock(parse_clock(args.start), 0)
        except ValueError as e:
            sys.exit(str(e))
        store.put_race(race_date, race)
        print_race(race)
        standings, pending, late = rescore_day(store, race_date, rules)
        print_results(standings, pending, late, rules)
        return 0

    if args.cmd in {"standings", "finalize"}:
        try:
            standings, pending, late = rescore_day(store, race_date, rules)
        except ValueError as e:
            sys.exit(str(e))
        if args.cmd == "standings":
            print_race(race)
            print_results(standings, pending, late, rules)
            return 0

        if pending and not args.drop_pending:
            sys.exit(f"{len(pending)} finisher(s) are still unidentified (PENDING_ID). Fix the "
                     "roster or the detected fields, run standings again, or use --drop-pending "
                     "to finalize without them.")
        review = needs_review(standings, late)
        if review:
            sys.exit("The video suggests these boats were not racing (fenders out, no sails up, "
                     f"and so on): {', '.join(review)}.\nCheck the clip. Then run `exclude` if "
                     "they were not racing, or `confirm` if they were.")
        if race.get("entries") is None and not args.no_entries:
            sys.exit("No entry list is recorded, so DNFs cannot be known. Run set-entries, or "
                     "use --no-entries to count only boats that finished.")
        if not standings and not late and not race.get("entries"):
            sys.exit("Nothing to finalize: no finishers and no entries.")
        try:
            final = build_final(race, find_series(store.list_series(), race_date) or
                                {"id": race["series_id"]}, standings, late, store.roster(),
                                rules, dropped_pending=len(pending))
        except ValueError as e:
            sys.exit(str(e))
        store.save_final(race_date, final)
        race["status"] = "final"
        store.put_race(race_date, race)
        finished = sum(1 for r in final["results"] if r["status"] == "FINISHED")
        print(f"Finalized {race_date}: {len(final['results'])} boat(s), {finished} finished, "
              f"{len(final['results']) - finished} DNF.")
        if args.publish:
            publish(store, None)
        return 0

    if args.cmd == "reopen":
        existed = store.delete_final(race_date)
        race["status"] = "open"
        store.put_race(race_date, race)
        print("Reopened." if existed else "That race was not final.")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
