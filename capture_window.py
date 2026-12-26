#!/usr/bin/env python3
"""BEERCAM cost guardrail: save short clips only when something moves at the finish line.

Reads a camera/stream/file, watches a narrow vertical region of interest (ROI) at
the finish line, and writes a 15 s clip (with a short pre-roll) when motion lasts a
few consecutive frames. Nothing is recorded, and the stream is not even opened,
outside the scheduled race window. Only these clips go to Gemini.

Clips are named finish_YYYYMMDD_HHMMSS.mp4 using the wall-clock time of their first
frame; analyze_finish.py reads the video start time from that name.

Examples:
    python capture_window.py --source rtsp://cam/stream --window 18:00-20:30
    python capture_window.py --source test.mp4 --ignore-window     # offline test

Notes:
  * Clip length assumes the stream delivers its nominal frame rate.
  * Pre-roll frames are held in memory (about 6 MB per 1080p frame).
  * Default codec mp4v works everywhere in OpenCV; use --fourcc avc1 for H.264 if
    your OpenCV build supports it.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
from dotenv import load_dotenv

from beercam_common import parse_clock

log = logging.getLogger("capture_window")
_stop = False


def _handle_signal(signum, frame):
    global _stop
    _stop = True


def env_float(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def parse_window(value: str) -> tuple[float, float]:
    start, _, end = value.partition("-")
    return parse_clock(start), parse_clock(end)


def in_window(now: datetime, window: tuple[float, float]) -> bool:
    secs = now.hour * 3600 + now.minute * 60 + now.second
    start, end = window
    if start <= end:
        return start <= secs <= end
    return secs >= start or secs <= end  # window spans midnight


def open_source(source: str) -> cv2.VideoCapture:
    return cv2.VideoCapture(int(source) if source.isdigit() else source)


def main() -> int:
    load_dotenv()
    p = argparse.ArgumentParser(description="Motion-triggered finish-line clip recorder.")
    p.add_argument("--source", default=os.getenv("VIDEO_SOURCE"),
                   help="RTSP URL, camera index, or video file")
    p.add_argument("--window",
                   default=f"{os.getenv('RACE_WINDOW_START', '18:30')}-{os.getenv('RACE_WINDOW_END', '22:00')}",
                   help="race window HH:MM-HH:MM (local time)")
    p.add_argument("--ignore-window", action="store_true", help="record at any time (testing)")
    p.add_argument("--roi-x", nargs=2, type=float, metavar=("MIN", "MAX"),
                   default=[env_float("ROI_X_MIN", 0.48), env_float("ROI_X_MAX", 0.52)])
    p.add_argument("--roi-y", nargs=2, type=float, metavar=("MIN", "MAX"),
                   default=[env_float("ROI_Y_MIN", 0.0), env_float("ROI_Y_MAX", 1.0)])
    p.add_argument("--min-ratio", type=float, default=env_float("MOTION_MIN_RATIO", 0.02),
                   help="fraction of ROI pixels that must change to count as motion")
    p.add_argument("--min-frames", type=int, default=3,
                   help="consecutive motion frames required to trigger")
    p.add_argument("--clip-seconds", type=float, default=env_float("CLIP_SECONDS", 15))
    p.add_argument("--pre-roll", type=float, default=env_float("PRE_ROLL_SECONDS", 2))
    p.add_argument("--max-clips-per-day", type=int,
                   default=int(env_float("MAX_CLIPS_PER_DAY", 200)))
    p.add_argument("--out-dir", default=os.getenv("CLIP_DIR", "clips"))
    p.add_argument("--fps", type=float, default=15.0,
                   help="fallback frame rate when the source does not report one")
    p.add_argument("--fourcc", default="mp4v")
    p.add_argument("--warmup-frames", type=int, default=60,
                   help="frames used to learn the background before triggering")
    args = p.parse_args()

    if not args.source:
        p.error("set --source or VIDEO_SOURCE")
    (x0f, x1f), (y0f, y1f) = args.roi_x, args.roi_y
    if not (0 <= x0f < x1f <= 1 and 0 <= y0f < y1f <= 1):
        p.error("ROI values must satisfy 0 <= min < max <= 1")
    window = parse_window(args.window)
    is_file = Path(args.source).is_file()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    cap: cv2.VideoCapture | None = None
    subtractor = None
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    fps = args.fps
    clip_frames = 0
    roi = (0, 0, 0, 0)
    pre_buffer: deque = deque()
    writer: cv2.VideoWriter | None = None
    frames_left = 0
    streak = 0
    seen = 0
    clip_day, clips_today = None, 0

    def finish_clip():
        nonlocal writer, streak
        if writer is not None:
            writer.release()
            writer = None
            log.info("clip saved")
        streak = 0
        pre_buffer.clear()

    try:
        while not _stop:
            now = datetime.now()
            active = args.ignore_window or in_window(now, window)

            if not active and writer is None:
                if cap is not None:
                    log.info("outside race window; closing stream")
                    cap.release()
                    cap = None
                time.sleep(15)
                continue

            if cap is None:
                cap = open_source(args.source)
                if not cap.isOpened():
                    log.error("cannot open %s; retrying in 10 s", args.source)
                    cap.release()
                    cap = None
                    time.sleep(10)
                    continue
                reported = cap.get(cv2.CAP_PROP_FPS)
                fps = reported if reported and reported > 1 else args.fps
                clip_frames = int(args.clip_seconds * fps)
                pre_buffer = deque(maxlen=max(1, int(args.pre_roll * fps)))
                subtractor = cv2.createBackgroundSubtractorMOG2(
                    history=500, varThreshold=25, detectShadows=True)
                seen = 0
                log.info("stream open at %.1f fps; ROI x=%s y=%s", fps, args.roi_x, args.roi_y)

            ok, frame = cap.read()
            if not ok:
                if is_file:
                    log.info("end of file")
                    break
                log.warning("frame read failed; reconnecting")
                cap.release()
                cap = None
                time.sleep(5)
                continue

            h, w = frame.shape[:2]
            roi = (int(x0f * w), int(y0f * h), int(x1f * w), int(y1f * h))

            if writer is not None:
                writer.write(frame)
                frames_left -= 1
                if frames_left <= 0:
                    finish_clip()
                continue

            pre_buffer.append((datetime.now(), frame))

            gray = cv2.GaussianBlur(
                cv2.cvtColor(frame[roi[1]:roi[3], roi[0]:roi[2]], cv2.COLOR_BGR2GRAY), (5, 5), 0)
            mask = subtractor.apply(gray)
            seen += 1
            if seen <= args.warmup_frames:
                continue
            _, mask = cv2.threshold(mask, 200, 255, cv2.THRESH_BINARY)  # drops shadow pixels
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
            ratio = cv2.countNonZero(mask) / mask.size
            streak = streak + 1 if ratio >= args.min_ratio else 0
            if streak < args.min_frames:
                continue

            today = now.date()
            if clip_day != today:
                clip_day, clips_today = today, 0
            if clips_today >= args.max_clips_per_day:
                if clips_today == args.max_clips_per_day:
                    log.warning("daily clip limit (%d) reached; ignoring motion", clips_today)
                    clips_today += 1
                streak = 0
                continue

            start_ts = pre_buffer[0][0]
            path = out_dir / f"finish_{start_ts:%Y%m%d_%H%M%S}.mp4"
            writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*args.fourcc), fps, (w, h))
            if not writer.isOpened():
                log.error("cannot open video writer for %s (codec %s)", path, args.fourcc)
                writer = None
                return 1
            for _, f in pre_buffer:
                writer.write(f)
            frames_left = max(0, clip_frames - len(pre_buffer))
            clips_today += 1
            log.info("motion (ratio %.3f): recording %s", ratio, path)
            pre_buffer.clear()
    finally:
        finish_clip()
        if cap is not None:
            cap.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
