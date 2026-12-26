"""Stills from the clips for the crossings a person should look at, on one local page.

The page is for the reviewer only. It shows frames from private clips, so it is written
to a local folder and never published.
"""

from __future__ import annotations

from html import escape as e
from pathlib import Path

# Flags that mean "someone should look at this crossing".
REVIEW_FLAG_PREFIXES = (
    "possible_non_racer", "visual_match_verify", "overlap", "low_confidence",
    "credit:no_spinnaker", "duplicate_of", "finished_before_start", "after_cutoff",
)
OFFSETS = (("3 s before", -3.0), ("at the line", 0.0), ("2 s after", 2.0))


def select_for_review(docs: list[dict], include_all: bool = False) -> list[dict]:
    """Crossings worth a look: unidentified, or carrying a flag that asks for review."""
    out = []
    for d in docs:
        if d.get("dismissed") or d.get("status") in {"NOT_RACING", "DISMISSED"}:
            continue
        flags = d.get("flags") or []
        if include_all or d.get("status") == "PENDING_ID" or any(
            f.startswith(REVIEW_FLAG_PREFIXES) for f in flags
        ):
            out.append(d)
    return sorted(out, key=lambda d: d["finish_clock"])


def extract_frames(video_path: str, offsets: list[float], max_width: int = 960) -> list[bytes | None]:
    """JPEG bytes of the frame at each offset in seconds, or None where it cannot be read."""
    import cv2

    cap = cv2.VideoCapture(video_path)
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 0
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        last = (frames - 1) / fps if fps and frames else None
        out: list[bytes | None] = []
        for t in offsets:
            t = max(0.0, t if last is None else min(t, last))
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ok, frame = cap.read()
            if not ok:
                out.append(None)
                continue
            h, w = frame.shape[:2]
            if w > max_width:
                frame = cv2.resize(frame, (max_width, int(h * max_width / w)))
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
            out.append(buf.tobytes() if ok else None)
        return out
    finally:
        cap.release()


def _commands(d: dict, race_date: str) -> list[str]:
    cmds = []
    sail = d.get("matched_sail") or (d.get("detected") or {}).get("sail_number")
    flags = d.get("flags") or []
    if d.get("status") == "PENDING_ID":
        cmds.append(f"python admin.py dismiss --date {race_date} {d['id']}   # not a racer")
        cmds.append("# or add the boat to roster.csv, run seed-roster, then standings")
    elif sail and "possible_non_racer" in flags:
        cmds.append(f'python admin.py exclude --date {race_date} "{sail}"   # was not racing')
        cmds.append(f'python admin.py confirm --date {race_date} "{sail}"   # was racing')
    return cmds


def render_review_page(race_date: str, items: list[dict]) -> str:
    """items: race_results docs, each with an extra 'images': [(label, relative path)]."""
    parts = [
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>Review {e(race_date)}</title><style>"
        "body{font-family:system-ui,sans-serif;max-width:75rem;margin:1.5rem auto;padding:0 1rem}"
        ".item{border:1px solid #ccc;border-radius:6px;padding:.8rem;margin:1rem 0}"
        ".imgs{display:flex;gap:.5rem;flex-wrap:wrap}.imgs figure{margin:0;flex:1 1 18rem}"
        ".imgs img{width:100%}figcaption{font-size:.85rem;color:#555}"
        "td{padding:.1rem .8rem .1rem 0;vertical-align:top}code,pre{background:#f4f4f4;padding:.1rem .3rem}"
        ".warn{color:#a40}</style></head><body>"
        f"<h1>Review: {e(race_date)}</h1>"
        "<p class=\"warn\">Private. These are stills from the clips. Do not publish this page.</p>"
        f"<p>{len(items)} crossing(s) to look at.</p>"
    ]
    for d in items:
        det = d.get("detected") or {}
        who = d.get("matched_boat") or "Unidentified"
        parts.append(
            f"<div class=\"item\"><h2>{e(d['finish_time'])} &nbsp; {e(who)}</h2><table>"
            f"<tr><td>Status</td><td>{e(str(d.get('status')))}</td></tr>"
            f"<tr><td>Flags</td><td>{e(', '.join(d.get('flags') or []) or '-')}</td></tr>"
            f"<tr><td>Gemini saw</td><td>{e(det.get('visual_description') or '-')}</td></tr>"
            f"<tr><td>Sail # / name read</td><td>{e(str(det.get('sail_number')))} / "
            f"{e(str(det.get('boat_name')))}</td></tr>"
            f"<tr><td>Looks like racing?</td><td>{e(str(det.get('racing_status')))}"
            f" {e(det.get('racing_notes') or '')}</td></tr>"
            f"<tr><td>Life jacket waved</td><td>{e(str(det.get('life_jacket_waved')))}"
            f" {e(det.get('credit_notes') or '')}</td></tr>"
            f"<tr><td>Clip</td><td>{e(d.get('clip_name') or '')}</td></tr></table>"
        )
        imgs = d.get("images") or []
        if imgs:
            parts.append("<div class=\"imgs\">" + "".join(
                f"<figure><img src=\"{e(path)}\" alt=\"{e(label)}\"><figcaption>{e(label)}"
                "</figcaption></figure>" for label, path in imgs) + "</div>")
        else:
            parts.append("<p class=\"warn\">No frames: the clip could not be found or read.</p>")
        cmds = _commands(d, race_date)
        if cmds:
            parts.append("<pre>" + e("\n".join(cmds)) + "</pre>")
        parts.append("</div>")
    if not items:
        parts.append("<p>Nothing needs review.</p>")
    parts.append("</body></html>")
    return "".join(parts)


def write_review(race_date: str, items: list[dict], frames: dict[str, list[bytes | None]],
                 out_dir: Path) -> Path:
    """Write frames and index.html under out_dir/race_date. frames is keyed by doc id."""
    base = out_dir / race_date
    (base / "frames").mkdir(parents=True, exist_ok=True)
    for d in items:
        d["images"] = []
        for n, (label, _) in enumerate(OFFSETS):
            data = (frames.get(d["id"]) or [None] * len(OFFSETS))[n]
            if data:
                rel = f"frames/{d['id']}_{n}.jpg"
                (base / rel).write_bytes(data)
                d["images"].append((label, rel))
    index = base / "index.html"
    index.write_text(render_review_page(race_date, items))
    return index
