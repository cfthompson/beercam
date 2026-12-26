"""Read a course caller's report of which boats started: a voice memo, a photo of a
sign-in sheet, or pasted text.

Gemini turns the message into a list of mentions. Matching those mentions to the roster
is done here, in plain code, so a misheard name never silently becomes the wrong boat:
anything that does not match cleanly is returned for a person to look at.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

from google.genai import types
from pydantic import BaseModel, Field

from score_race import norm_name, norm_sail

# MIME types Gemini 2.5 on Vertex AI accepts. iPhone photos are HEIC by default and are
# not on the list, so convert those to JPEG first.
AUDIO_TYPES = {
    ".m4a": "audio/m4a", ".mp4": "audio/mp4", ".mp3": "audio/mp3", ".wav": "audio/wav",
    ".aac": "audio/x-aac", ".flac": "audio/flac", ".ogg": "audio/ogg", ".oga": "audio/ogg",
    ".webm": "audio/webm",
}
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".webp": "image/webp"}
TEXT_SUFFIXES = {".txt", ".md", ".csv"}
MAX_FILE_BYTES = 40 * 1024 * 1024  # a voice memo is well under 1 MB; this is just a guard

FUZZY_CUTOFF = 0.8


class Mention(BaseModel):
    as_heard: str = Field(
        description="The words as spoken or written, for example 'Second Wind' or "
        "'one two seven four'."
    )
    boat_name: Optional[str] = Field(description="The boat name, or null if only a number was given.")
    sail_number: Optional[str] = Field(
        description="The sail number as digits with any letters said, for example "
        "'USA 1274'. Null if no number was given."
    )
    confidence: Literal["high", "medium", "low"]


class StartListReading(BaseModel):
    starters: list[Mention]
    other_notes: Optional[str] = Field(
        description="Anything else the speaker said that a race officer should see: boats "
        "that retired after starting, boats that did not start, OCS calls, postponements. "
        "Null if nothing."
    )


def build_prompt(roster: list[dict]) -> str:
    known = "\n".join(f"- {b['boat_name']} ({b['sail_number']})" for b in roster)
    return f"""This message is from the course caller of a sailboat race: the person who
signals the starts. They are reporting which boats started the race.

List every boat they say started, one entry per boat.

Rules:
- Include a boat that started and later retired. Describe the retirement in other_notes.
- Do not include a boat said not to have started, or said to have withdrawn before the
  start. Mention it in other_notes instead.
- Sail numbers may be spoken as digits ("one two seven four") or in groups ("twelve
  seventy-four"). Write them as digits. Keep a letter prefix such as USA only if it was
  said or written.
- If a name sounds like one of the known boats below, use that boat's spelling. If it
  matches none of them, write exactly what you heard. Never invent a boat or a number.
- If the speaker gives a boat both ways ("Second Wind, fourteen eleven"), fill in both.
- If you cannot make out a name or number, include the mention with confidence "low" and
  put what you could hear in as_heard.
- List each boat once. If nothing in the message names a boat, return an empty list.

Known boats, for spelling only. The speaker may mention boats that are not on this list:
{known}"""


def _part_for(path: Path) -> types.Part:
    suffix = path.suffix.lower()
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"{path.name} is too large ({path.stat().st_size // 1_000_000} MB)")
    if suffix in AUDIO_TYPES:
        return types.Part.from_bytes(data=path.read_bytes(), mime_type=AUDIO_TYPES[suffix])
    if suffix in IMAGE_TYPES:
        return types.Part.from_bytes(data=path.read_bytes(), mime_type=IMAGE_TYPES[suffix])
    if suffix in TEXT_SUFFIXES:
        return types.Part.from_text(text=path.read_text())
    if suffix in {".heic", ".heif"}:
        raise ValueError("HEIC photos are not supported. Convert to JPEG first, or share "
                         "the photo as 'Most Compatible' from your phone.")
    raise ValueError(f"Unsupported file type {suffix!r}. Use audio (m4a, mp3, wav, ogg, "
                     "flac, aac, webm), an image (jpg, png, webp) or text (txt).")


def message_kind(path: Path | None) -> str:
    if path is None:
        return "text"
    suffix = path.suffix.lower()
    return "audio" if suffix in AUDIO_TYPES else "image" if suffix in IMAGE_TYPES else "text"


def extract_start_list(
    client: Any, model: str, roster: list[dict], path: Path | None = None, text: str | None = None
) -> StartListReading:
    """Ask Gemini to read the message. Give either a file or pasted text."""
    if (path is None) == (text is None):
        raise ValueError("give either a file or text")
    part = _part_for(path) if path else types.Part.from_text(text=text)
    response = client.models.generate_content(
        model=model,
        contents=[part, build_prompt(roster)],
        config=types.GenerateContentConfig(
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=StartListReading,
        ),
    )
    reading = response.parsed
    if not isinstance(reading, StartListReading):
        raise ValueError(f"Unparseable model output: {response.text}")
    return reading


@dataclass
class Match:
    boat_name: str
    sail_number: str  # the roster's spelling
    method: str  # sail_number, boat_name or fuzzy_name
    as_heard: str
    confidence: str


@dataclass
class Unresolved:
    as_heard: str
    boat_name: str | None
    sail_number: str | None
    confidence: str
    reason: str


def resolve_mentions(
    mentions: list[Mention], roster: list[dict]
) -> tuple[list[Match], list[Unresolved]]:
    """Match mentions to roster boats. Anything doubtful is returned as unresolved."""
    by_sail = {norm_sail(b["sail_number"]): b for b in roster}
    by_name = {norm_name(b["boat_name"]): b for b in roster}
    matches: dict[str, Match] = {}
    unresolved: list[Unresolved] = []

    def fail(m: Mention, reason: str) -> None:
        unresolved.append(Unresolved(m.as_heard, m.boat_name, m.sail_number, m.confidence, reason))

    for m in mentions:
        sail_hit = by_sail.get(norm_sail(m.sail_number)) if norm_sail(m.sail_number) else None
        name_key = norm_name(m.boat_name)
        name_hit = by_name.get(name_key) if name_key else None
        method = None

        if sail_hit and name_hit and sail_hit is not name_hit:
            fail(m, f"the name points to {name_hit['boat_name']} but the number points to "
                    f"{sail_hit['boat_name']}")
            continue
        boat = sail_hit or name_hit
        if sail_hit:
            method = "sail_number"
        elif name_hit:
            method = "boat_name"
        elif name_key:
            close = difflib.get_close_matches(name_key, list(by_name), n=2, cutoff=FUZZY_CUTOFF)
            if len(close) == 1:
                boat, method = by_name[close[0]], "fuzzy_name"
            elif len(close) > 1:
                fail(m, "the name is close to more than one boat: "
                        + ", ".join(by_name[c]["boat_name"] for c in close))
                continue
        if boat is None:
            fail(m, "not in the roster" if (name_key or norm_sail(m.sail_number))
                 else "no name or number")
            continue
        if boat["sail_number"] in matches:
            continue  # said twice
        matches[boat["sail_number"]] = Match(
            boat["boat_name"], boat["sail_number"], method, m.as_heard, m.confidence)
    return list(matches.values()), unresolved
