"""Small helpers shared by the BEERCAM scripts (no heavy dependencies)."""

from __future__ import annotations

import re
from pathlib import Path

CLIP_NAME_RE = re.compile(r"(\d{8})_(\d{6})")


def parse_clock(value: str) -> float:
    """Parse 'HH:MM', 'HH:MM:SS' or 'HH:MM:SS.s' into seconds since midnight."""
    parts = value.strip().split(":")
    if not 2 <= len(parts) <= 3:
        raise ValueError(f"expected HH:MM[:SS], got {value!r}")
    h, m = int(parts[0]), int(parts[1])
    s = float(parts[2]) if len(parts) == 3 else 0.0
    if not (0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60):
        raise ValueError(f"clock value out of range: {value!r}")
    return h * 3600 + m * 60 + s


def format_clock(seconds: float, decimals: int = 1) -> str:
    seconds = seconds % 86400
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    width = 3 + decimals if decimals else 2
    return f"{int(h):02d}:{int(m):02d}:{s:0{width}.{decimals}f}"


def format_duration(seconds: float) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:04.1f}"


def clock_from_clip_name(path: str) -> str | None:
    """Return 'HH:MM:SS' from a capture_window.py clip name (finish_YYYYMMDD_HHMMSS.mp4)."""
    m = CLIP_NAME_RE.search(Path(path).name)
    if not m:
        return None
    t = m.group(2)
    return f"{t[0:2]}:{t[2:4]}:{t[4:6]}"


def date_from_clip_name(path: str) -> str | None:
    """Return 'YYYY-MM-DD' from a capture_window.py clip name, or None."""
    m = CLIP_NAME_RE.search(Path(path).name)
    if not m:
        return None
    d = m.group(1)
    return f"{d[0:4]}-{d[4:6]}-{d[6:8]}"
