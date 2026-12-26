#!/usr/bin/env python3
"""BEERCAM finish-line video analyzer.

Sends a finish-line clip (local file or gs:// URI) to Gemini and writes every
boat crossing it as structured JSON.

Gemini only knows time *within the clip*. To turn that into a wall-clock finish time we
also need the time at which the clip starts. capture_window.py encodes it in the file
name (finish_YYYYMMDD_HHMMSS.mp4); for any other file, pass --video-start. Start times
and elapsed time are worked out later, in scoring.

Examples:
    python analyze_finish.py clips/finish_20250614_183512.mp4
    python analyze_finish.py gs://my-bucket/finish.mp4 --video-start 18:41:10
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import time
from pathlib import Path
from typing import Literal, Optional

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from beercam_common import clock_from_clip_name, parse_clock

DEFAULT_MODEL = "gemini-2.5-flash"
# Vertex AI limits a request to ~20 MB, so larger local files must go via GCS.
VERTEX_INLINE_LIMIT = 18 * 1024 * 1024


class AnalysisError(RuntimeError):
    """Configuration or input problem that retrying will not fix, or unusable output."""


DEFAULT_LINE_DESCRIPTION = (
    "the vertical line at the center of the frame, between the committee boat and "
    "the pin/mark"
)


class CrossingEvent(BaseModel):
    crossing_offset_seconds: float = Field(
        description="Seconds from the very start of the video (0.0) at which the "
        "boat's bow crosses the finish line. Use one decimal place."
    )
    sail_number: Optional[str] = Field(
        description="Sail number exactly as legible, e.g. 'USA 1274', or null if "
        "obscured, partly visible or unreadable."
    )
    boat_name: Optional[str] = Field(
        description="Boat name if legible on the hull or transom, otherwise null."
    )
    visual_description: str = Field(
        description="Hull color, sail colors (main/headsail/spinnaker), boat type "
        "or class if recognizable, and any distinguishing features."
    )
    confidence: Literal["high", "medium", "low"]
    overlap_warning: bool = Field(
        description="True if another boat obscured the view of this boat, or if "
        "another boat crossed within 1 second of it."
    )
    life_jacket_waved: bool = Field(
        description="True only if a crew member is clearly holding up and waving a "
        "life jacket (PFD) within about 3 seconds before or after this boat's bow "
        "crosses the line. A life jacket merely being worn does not count."
    )
    racing_status: Literal["racing", "not_racing", "unclear"] = Field(
        description="Whether the boat looks like it is racing. 'not_racing' only if the "
        "visible cues point away from racing: fenders hung over the side, no sails set "
        "while moving (under engine), sails furled or lowered, a relaxed crew not trimming "
        "or hiking, bimini or awning up. 'racing' if sails are trimmed for speed, a "
        "spinnaker is set, or crew are working the boat or waving a life jacket. "
        "'unclear' when you cannot tell, which is the right answer for most distant boats."
    )
    racing_notes: Optional[str] = Field(
        description="One short sentence naming the cues behind racing_status, or null."
    )
    credit_notes: Optional[str] = Field(
        description="One short sentence on what was seen that supports "
        "life_jacket_waved, or null."
    )


class FinishAnalysis(BaseModel):
    crossings: list[CrossingEvent]


def build_prompt(line_description: str) -> str:
    return f"""You are the electronic eyes of a sailboat race committee. The video is
from a fixed camera at the finish line of a sailboat race.

Finish line: {line_description}

Task: report EVERY boat that crosses the finish line during the video, in order.

Rules:
- A boat finishes at the instant its bow (the foremost part of the hull) crosses the
  finish line. Report that instant as crossing_offset_seconds, measured from the
  start of the video (0.0), to a tenth of a second. Do not use the time the boat
  first appears or the time its stern clears the line.
- Include only boats that actually cross the line. Boats that sail near, tack away,
  or are merely visible in the background do not count.
- Only sailboats can be in this race: monohulls and multihulls with a mast and sails
  (including foiling sailboats, and sailboats whose sails are down or furled and are
  being motored). Never report any of these, even if they cross the line: the committee
  boat and mark-set boats, powerboats, fishing boats, ferries and spectator boats, jet
  skis, kayaks, canoes, rowing shells, stand up paddleboards, e-foils and other
  motorized or hydrofoil boards, windsurfers, wing foils and kiteboards. If you are
  unsure whether a craft is a sailboat, do not report it.
- Poor light is normal. For silhouetted, backlit or glare-affected boats, use hull
  shape, rig, sail shape, spinnaker color and class cues to describe the boat. Say
  in visual_description that the boat was silhouetted. Lower the confidence.
- Never guess a sail number or boat name. If any digit or letter is not clearly
  legible, return null for that field and put what you can see in
  visual_description.
- Set overlap_warning to true if another boat blocks the view of this boat at or
  near the crossing, or if two boats cross within 1 second of each other. Set it
  on both boats.
- life_jacket_waved: a boat signals "no spinnaker" by waving a life jacket as it
  finishes. Attribute the signal to the boat whose crew is waving it. Default to
  false. When boats overlap and you cannot tell which crew waved it, say so in
  credit_notes and set overlap_warning.
- racing_status: some boats that cross the line are not racing (daysailers, boats
  motoring home). Judge only from what you can see and never from how fast the boat is.
  Use "not_racing" for clear cues such as fenders out or no sails up while moving. Use
  "unclear" when unsure. A boat whose crew waves a life jacket is racing. This is only
  a hint for a human reviewer, so do not drop a boat from the list because of it.
- confidence: "high" means the crossing time and the boat's identity are both
  clear. "medium" means one of them is uncertain. "low" means either is a best
  effort.
- If no boat crosses the line, return an empty list.
- Sort by crossing_offset_seconds, ascending."""


def make_client() -> tuple[genai.Client, bool]:
    """Return (client, is_vertex). Vertex when GOOGLE_GENAI_USE_VERTEXAI is true."""
    load_dotenv()
    if os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in {"1", "true", "yes"}:
        project = os.getenv("GOOGLE_CLOUD_PROJECT")
        if not project:
            raise AnalysisError("GOOGLE_CLOUD_PROJECT must be set when using Vertex AI.")
        location = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
        return genai.Client(vertexai=True, project=project, location=location), True
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not key:
        raise AnalysisError(
            "Set GEMINI_API_KEY (AI Studio) or GOOGLE_GENAI_USE_VERTEXAI=true (see .env.example)."
        )
    return genai.Client(api_key=key), False


def build_video_part(
    client: genai.Client, is_vertex: bool, source: str, fps: float
) -> tuple[types.Part, Optional[str]]:
    """Return (video part, uploaded file name to delete afterwards or None)."""
    meta = types.VideoMetadata(fps=fps)
    mime = mimetypes.guess_type(source)[0] or "video/mp4"

    if source.startswith("gs://"):
        if not is_vertex:
            raise AnalysisError(
                "gs:// URIs need the Vertex AI backend. Download the file for AI Studio testing."
            )
        part = types.Part(
            file_data=types.FileData(file_uri=source, mime_type=mime), video_metadata=meta
        )
        return part, None

    path = Path(source)
    if not path.is_file():
        raise AnalysisError(f"Video not found: {source}")

    if is_vertex:
        if path.stat().st_size > VERTEX_INLINE_LIMIT:
            raise AnalysisError(
                f"{path.name} is too large to send inline to Vertex AI. "
                "Upload it to GCS (gcloud storage cp) and pass the gs:// URI."
            )
        part = types.Part(
            inline_data=types.Blob(data=path.read_bytes(), mime_type=mime), video_metadata=meta
        )
        return part, None

    # AI Studio: upload through the Files API and wait for processing.
    uploaded = client.files.upload(file=str(path), config=types.UploadFileConfig(mime_type=mime))
    while uploaded.state is not None and uploaded.state.name == "PROCESSING":
        time.sleep(2)
        uploaded = client.files.get(name=uploaded.name)
    if uploaded.state is not None and uploaded.state.name != "ACTIVE":
        raise AnalysisError(f"File upload failed with state {uploaded.state.name}")
    part = types.Part(
        file_data=types.FileData(file_uri=uploaded.uri, mime_type=uploaded.mime_type),
        video_metadata=meta,
    )
    return part, uploaded.name


def analyze_video(
    client: genai.Client,
    is_vertex: bool,
    source: str,
    model: str = DEFAULT_MODEL,
    fps: float = 4.0,
    line_description: str = DEFAULT_LINE_DESCRIPTION,
) -> list[dict]:
    """Ask Gemini for every finish-line crossing in the video, sorted by time.

    Raises AnalysisError for input problems and unusable output. Errors from the
    API itself (google.genai.errors.APIError) propagate unchanged.
    """
    part, uploaded_name = build_video_part(client, is_vertex, source, fps)
    try:
        response = client.models.generate_content(
            model=model,
            contents=[part, build_prompt(line_description)],
            config=types.GenerateContentConfig(
                temperature=0.0,
                response_mime_type="application/json",
                response_schema=FinishAnalysis,
            ),
        )
    finally:
        if uploaded_name:
            try:
                client.files.delete(name=uploaded_name)
            except Exception as e:  # cleanup only; don't mask the real result
                print(f"warning: could not delete uploaded file: {e}", file=sys.stderr)

    analysis = response.parsed
    if not isinstance(analysis, FinishAnalysis):
        raise AnalysisError(f"Unparseable model output: {response.text}")
    return sorted(
        (c.model_dump() for c in analysis.crossings),
        key=lambda c: c["crossing_offset_seconds"],
    )


def main() -> int:
    load_dotenv()
    p = argparse.ArgumentParser(description="Detect finish-line crossings with Gemini.")
    p.add_argument("video", help="local video path or gs:// URI")
    p.add_argument("--video-start", metavar="HH:MM:SS",
                   help="wall-clock time at the first frame of the video "
                   "(default: parsed from a capture_window.py file name)")
    p.add_argument("--line-description", default=DEFAULT_LINE_DESCRIPTION,
                   help="where the finish line is in the picture")
    p.add_argument("--model", default=os.getenv("GEMINI_MODEL", DEFAULT_MODEL))
    p.add_argument("--fps", type=float, default=4.0,
                   help="frames sampled per second (API default is 1, too coarse for "
                   "close finishes)")
    p.add_argument("--out", default="crossings.json")
    args = p.parse_args()

    video_start = args.video_start or clock_from_clip_name(args.video)
    if not video_start:
        p.error("cannot infer the video's start time from its name; pass --video-start")
    try:
        parse_clock(video_start)
    except ValueError as e:
        p.error(str(e))

    try:
        client, is_vertex = make_client()
        crossings = analyze_video(client, is_vertex, args.video, args.model, args.fps,
                                  args.line_description)
    except AnalysisError as e:
        sys.exit(str(e))

    result = {
        "video": args.video,
        "model": args.model,
        "video_start": video_start,
        "crossings": crossings,
    }
    Path(args.out).write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    print(f"\nSaved {len(crossings)} crossing(s) to {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
