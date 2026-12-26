#!/usr/bin/env python3
"""BEERCAM admin tool for the Firestore data the worker uses.

    python admin.py seed-roster [roster.csv] [--prune]
    python admin.py set-race-start 18:30:00 [--date YYYY-MM-DD]
    python admin.py standings [--date YYYY-MM-DD]
    python admin.py reset-clip finish_20250614_183512.mp4

Uses Application Default Credentials and GOOGLE_CLOUD_PROJECT (from .env).
The date defaults to today, local time, which matches the date in clip file names.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from dotenv import load_dotenv

from beercam_common import parse_clock
from firestore_store import Store, clip_id_for, rescore_day
from score_race import load_roster, print_results
from scoring_rules import load_rules


def main() -> int:
    load_dotenv()
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--rules", default="rules.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("seed-roster", help="upload roster.csv to Firestore")
    s.add_argument("csv", nargs="?", default="roster.csv")
    s.add_argument("--prune", action="store_true",
                   help="delete Firestore boats that are not in the CSV")

    s = sub.add_parser("set-race-start", help="record the race start and rescore that day")
    s.add_argument("race_start", metavar="HH:MM:SS")
    s.add_argument("--date", default=date.today().isoformat())

    s = sub.add_parser("standings", help="rescore a day from Firestore and print it")
    s.add_argument("--date", default=date.today().isoformat())

    s = sub.add_parser("reset-clip", help="allow a failed or finished clip to be processed again")
    s.add_argument("clip_name", help="object name in the bucket")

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
    if args.cmd == "set-race-start":
        try:
            parse_clock(args.race_start)
        except ValueError as e:
            p.error(str(e))
        store.set_race_start(args.date, args.race_start)
        print(f"Race start for {args.date} set to {args.race_start}.")

    standings, pending = rescore_day(store, args.date, rules)
    if store.race_start(args.date) is None and store.crossings_for_date(args.date):
        print(f"Crossings exist for {args.date} but no race start is set. "
              f"Run: python admin.py set-race-start HH:MM:SS --date {args.date}")
        return 1
    print(f"Race date {args.date}")
    print_results(standings, pending, rules)
    return 0


if __name__ == "__main__":
    sys.exit(main())
