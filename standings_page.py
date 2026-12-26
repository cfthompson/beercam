"""Static HTML for the public standings page. Pure functions: data in, strings out.

index.html lists every series. series/<id>.html shows one series: standings by
division, summary statistics, and the results of every finalized race.
"""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape as e

from beercam_common import format_duration
from series_stats import compute_series

CSS = """
body{font-family:system-ui,sans-serif;max-width:60rem;margin:1.5rem auto;padding:0 1rem;color:#1a1a1a}
h1{margin-bottom:.2rem}h2{margin-top:2rem;border-bottom:2px solid #ddd}
table{border-collapse:collapse;width:100%;margin:.5rem 0 1rem}
th,td{padding:.3rem .5rem;text-align:left;border-bottom:1px solid #e5e5e5}
th{background:#f4f4f4}td.n,th.n{text-align:right}
.muted{color:#666;font-size:.9rem}.dnf{color:#888}
details{margin:.5rem 0}summary{cursor:pointer;font-weight:600}
"""


def _page(title: str, body: str, updated: datetime) -> str:
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{e(title)}</title><style>{CSS}</style></head><body>{body}"
        f"<p class=\"muted\">Updated {updated:%Y-%m-%d %H:%M} UTC. Results are final once "
        "posted here.</p></body></html>"
    )


def _num(v, fmt: str = "{}") -> str:
    return "-" if v is None else fmt.format(v)


def _credit(r: dict) -> str:
    if not r.get("credits"):
        return ""
    short = {"roller_furling": "RF", "no_spinnaker": "NS"}
    codes = "+".join(short.get(c["name"], c["name"]) for c in r["credits"])
    return f"-{r['credit_percent']:g}% {codes}"


def _standings_table(rows: list[dict]) -> str:
    out = ["<table><tr><th class=\"n\">Rank</th><th>Boat</th><th>Sail #</th>"
           "<th class=\"n\">1st</th><th class=\"n\">2nd</th><th class=\"n\">3rd</th>"
           "<th class=\"n\">Entered</th><th class=\"n\">Finished</th><th class=\"n\">Finish %</th>"
           "<th class=\"n\">Avg place</th><th class=\"n\">Avg % behind winner</th></tr>"]
    for r in rows:
        rank = f"T{r['rank']}" if r["tied"] and r["firsts"] else str(r["rank"])
        out.append(
            f"<tr><td class=\"n\">{rank}</td><td>{e(r['boat_name'])}</td>"
            f"<td>{e(r['sail_number'])}</td><td class=\"n\">{r['firsts']}</td>"
            f"<td class=\"n\">{r['seconds']}</td><td class=\"n\">{r['thirds']}</td>"
            f"<td class=\"n\">{r['entered']}</td><td class=\"n\">{r['finished']}</td>"
            f"<td class=\"n\">{r['finish_rate'] * 100:.0f}%</td>"
            f"<td class=\"n\">{_num(r['avg_place'], '{:.1f}')}</td>"
            f"<td class=\"n\">{_num(r['avg_pct_behind_winner'], '{:.1f}')}</td></tr>")
    out.append("</table>")
    return "".join(out)


def _summary(s: dict) -> str:
    items = [
        f"Races held: <b>{s['races_held']}</b> "
        f"(start list recorded for {s['races_with_start_list']})",
        f"Average boats per race: <b>{s['avg_entries_per_race']}</b>",
        f"Different boats: <b>{s['unique_boats']}</b>",
    ]
    if s["most_wins"]:
        items.append(f"Most wins: <b>{e(', '.join(s['most_wins']['boats']))}</b> "
                     f"({s['most_wins']['wins']})")
    if s["largest_fleet"]:
        lf = s["largest_fleet"]
        items.append(f"Largest fleet: <b>{lf['entries']}</b> ({e(lf['division'])}, {e(lf['date'])})")
    if s["closest_finish"]:
        c = s["closest_finish"]
        items.append(f"Closest finish: <b>{c['margin_seconds']:g} s</b> corrected, "
                     f"{e(c['first'])} over {e(c['second'])} ({e(c['division'])}, {e(c['date'])})")
    return "<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>"


def _race_block(f: dict) -> str:
    starts = ", ".join(f"{e(d)} {e(t)}" for d, t in sorted(f["starts"].items()))
    divs: dict[str, list[dict]] = {}
    for r in f["results"]:
        divs.setdefault(r["division"], []).append(r)
    parts = [f"<details><summary>{e(f['race_date'])}</summary>"
             f"<p class=\"muted\">Starts: {starts}. Cutoff {e(f.get('cutoff') or '-')}. "
             f"Start list: {'recorded' if f.get('entries_recorded') else 'not recorded'}.</p>"]
    for div, rows in sorted(divs.items()):
        parts.append(f"<h3>{e(div)}</h3><table><tr><th class=\"n\">Place</th><th>Boat</th>"
                     "<th>Sail #</th><th class=\"n\">Elapsed</th>"
                     "<th class=\"n\">Corrected</th><th>Credit</th></tr>")
        for r in rows:
            if r["status"] == "FINISHED":
                parts.append(
                    f"<tr><td class=\"n\">{r['place']}</td><td>{e(r['boat_name'])}</td>"
                    f"<td>{e(r['sail_number'])}</td>"
                    f"<td class=\"n\">{format_duration(r['elapsed_seconds'])}</td>"
                    f"<td class=\"n\">{format_duration(r['corrected_seconds'])}</td>"
                    f"<td>{e(_credit(r))}</td></tr>")
            else:
                reason = "after cutoff" if r["dnf_reason"] == "after_cutoff" else "did not finish"
                parts.append(
                    f"<tr class=\"dnf\"><td class=\"n\">DNF</td><td>{e(r['boat_name'])}</td>"
                    f"<td>{e(r['sail_number'])}</td><td></td><td></td><td>{reason}</td></tr>")
        parts.append("</table>")
    parts.append("</details>")
    return "".join(parts)


def render_series_page(series: dict, finals: list[dict], updated: datetime | None = None) -> str:
    updated = updated or datetime.now(timezone.utc)
    stats = compute_series(finals)
    body = [f"<p><a href=\"../index.html\">All series</a></p><h1>{e(series.get('name') or series['id'])}</h1>"
            f"<p class=\"muted\">{e(series['start_date'])} to {e(series['end_date'])}. "
            "Standings rank boats by first-place finishes in their division. "
            "Boats with the same number of firsts share a rank. \"Entered\" counts boats on "
            "the race committee's start list plus boats that finished. Where no start list was "
            "recorded, boats that started but did not finish are not counted as DNF.</p>"]
    if not finals:
        body.append("<p>No races have been posted yet.</p>")
    else:
        for div, rows in stats["divisions"].items():
            body.append(f"<h2>{e(div)} standings</h2>{_standings_table(rows)}")
        body.append(f"<h2>Season statistics</h2>{_summary(stats['summary'])}")
        body.append("<h2>Race results</h2>")
        body += [_race_block(f) for f in sorted(finals, key=lambda f: f["race_date"], reverse=True)]
    return _page(series.get("name") or series["id"], "".join(body), updated)


def render_index(entries: list[tuple[dict, list[dict]]], updated: datetime | None = None) -> str:
    """entries: (series, its finals), in any order. Newest series first on the page."""
    updated = updated or datetime.now(timezone.utc)
    body = ["<h1>BEERCAM race results</h1>"]
    for series, finals in sorted(entries, key=lambda t: t[0]["start_date"], reverse=True):
        stats = compute_series(finals)
        s = stats["summary"]
        winner = ""
        if s["most_wins"]:
            winner = f" Most wins: {e(', '.join(s['most_wins']['boats']))} ({s['most_wins']['wins']})."
        body.append(
            f"<h2><a href=\"series/{e(series['id'])}.html\">"
            f"{e(series.get('name') or series['id'])}</a></h2>"
            f"<p class=\"muted\">{e(series['start_date'])} to {e(series['end_date'])}. "
            f"{s['races_held']} race(s) posted.{winner}</p>")
    if not entries:
        body.append("<p>No series yet.</p>")
    return _page("BEERCAM race results", "".join(body), updated)
