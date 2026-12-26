"""Review page: choosing crossings, extracting stills, rendering."""

import os

import cv2
import numpy as np

from fakes import ROOT

os.chdir(ROOT)

from review_frames import (  # noqa: E402
    OFFSETS,
    extract_frames,
    render_review_page,
    select_for_review,
    write_review,
)


def doc(i, status="SCORED", flags=(), offset=4.0, **extra):
    return {
        "id": f"2025-06-13__clip__{i:02d}", "status": status, "flags": list(flags),
        "finish_clock": 68000 + i, "finish_time": f"18:53:2{i}.0", "clip_name": "clip.mp4",
        "clip_uri": "gs://b/clip.mp4", "matched_boat": None if status == "PENDING_ID" else "Lazy Daze",
        "matched_sail": "USA 5518",
        "detected": {"crossing_offset_seconds": offset, "sail_number": "USA 5518",
                     "boat_name": None, "visual_description": "white hull", "racing_status": "not_racing",
                     "racing_notes": "fenders out", "life_jacket_waved": False, "credit_notes": None},
        **extra,
    }


def test_selection_keeps_flagged_and_unidentified_crossings():
    docs = [
        doc(0),                                              # clean
        doc(1, flags=["possible_non_racer"]),
        doc(2, status="PENDING_ID"),
        doc(3, flags=["credit:no_spinnaker"]),
        doc(4, flags=["medium_confidence"]),                 # not worth a look on its own
        doc(5, status="NOT_RACING", flags=["possible_non_racer"]),
        doc(6, flags=["possible_non_racer"], dismissed=True),
    ]
    ids = [d["id"][-2:] for d in select_for_review(docs)]
    assert ids == ["01", "02", "03"]
    assert len(select_for_review(docs, include_all=True)) == 5


def make_video(path, seconds=6, fps=10):
    w = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (320, 180))
    for i in range(seconds * fps):
        w.write(np.full((180, 320, 3), min(255, i * 4), np.uint8))
    w.release()


def test_frames_are_extracted_and_clamped(tmp_path):
    video = tmp_path / "c.mp4"
    make_video(video)
    frames = extract_frames(str(video), [1.0, 3.0, 99.0])  # last offset is past the end
    assert all(f and f[:2] == b"\xff\xd8" for f in frames)   # JPEG magic number
    assert extract_frames(str(tmp_path / "missing.mp4"), [1.0]) == [None]


def test_page_has_frames_commands_and_escapes_text():
    nasty = doc(1, flags=["possible_non_racer"])
    nasty["detected"]["visual_description"] = "<script>alert(1)</script>"
    nasty["images"] = [("at the line", "frames/a.jpg")]
    pend = doc(2, status="PENDING_ID")
    html = render_review_page("2025-06-13", [nasty, pend])
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    assert 'src="frames/a.jpg"' in html
    assert "python admin.py exclude --date 2025-06-13 &quot;USA 5518&quot;" in html
    assert f"python admin.py dismiss --date 2025-06-13 {pend['id']}" in html
    assert "No frames" in html            # the pending item has no images
    assert "Do not publish" in html


def test_empty_page_and_write(tmp_path):
    assert "Nothing needs review" in render_review_page("2025-06-13", [])
    d = doc(1, flags=["possible_non_racer"])
    jpg = b"\xff\xd8fake"
    index = write_review("2025-06-13", [d], {d["id"]: [jpg, None, jpg]}, tmp_path)
    assert index.is_file()
    assert len(list((tmp_path / "2025-06-13" / "frames").glob("*.jpg"))) == 2
    assert len(d["images"]) == 2 and len(OFFSETS) == 3
