"""Phase 0b monitor: watch the gadget image and report when clips appear and settle.

For every new clip it logs, in local time and as delays from the recording time in
the file name (UTC):

- ``first_seen``: first scan that lists the file;
- ``stable``: first scan with the same size as the previous one and a successful
  ``ffprobe`` (the clip is complete and readable).

Read-only: it never writes to the image. Results go to the console and to a CSV.

    sudo .venv/bin/python -m blink_describer.ingest.watch --interval 3
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import shutil
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from blink_describer.clips import parse_clip_path
from blink_describer.ingest.image import ImageError, list_clips, mounted_read_only
from blink_describer.media import MediaError, probe

logger = logging.getLogger("watch")

CSV_FIELDS = [
    "clip",
    "camera",
    "recorded_at_utc",
    "first_seen_utc",
    "stable_utc",
    "first_seen_delay_s",
    "stable_delay_s",
    "size_bytes",
    "duration_s",
    "name_parsed",
]


@dataclass
class Tracked:
    first_seen: datetime
    last_size: int
    stable_at: datetime | None = None


def _delay(recorded: datetime | None, at: datetime | None) -> str:
    if recorded is None or at is None:
        return ""
    return f"{(at - recorded).total_seconds():.1f}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.ingest.watch")
    parser.add_argument("--image", type=Path, default=Path("/mnt/ssd/blink/usb.img"))
    parser.add_argument("--interval", type=float, default=3.0, help="seconds between scans")
    parser.add_argument("--csv", type=Path, default=Path("phase0b_watch.csv"))
    parser.add_argument(
        "--copy-to",
        type=Path,
        help="copy each stable clip here, keeping the blink/YY-MM/YY-MM-DD layout",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if os.geteuid() != 0:
        print("Mounting the image needs root: run it with sudo.", file=sys.stderr)
        return 2

    tracked: dict[PurePosixPath, Tracked] = {}
    first_scan = True
    new_file = not args.csv.exists()
    with args.csv.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        if new_file:
            writer.writeheader()
        logger.info("watching %s every %.0f s (Ctrl+C to stop)", args.image, args.interval)
        while True:
            try:
                with mounted_read_only(args.image) as root:
                    now = datetime.now(UTC)
                    clips = list_clips(root)
                    if first_scan:
                        logger.info("%d clips already on the drive", len(clips))
                    for clip in clips:
                        state = tracked.get(clip.rel_path)
                        if state is None:
                            tracked[clip.rel_path] = Tracked(now, clip.size_bytes)
                            if not first_scan:
                                logger.info("NEW    %s (%d bytes)", clip.rel_path, clip.size_bytes)
                            else:
                                tracked[clip.rel_path].stable_at = now  # pre-existing
                            continue
                        if state.stable_at is not None:
                            continue
                        if clip.size_bytes != state.last_size:
                            state.last_size = clip.size_bytes
                            continue
                        try:
                            info = probe(root / Path(*clip.rel_path.parts))
                        except MediaError:
                            continue
                        state.stable_at = now
                        name = parse_clip_path(Path(*clip.rel_path.parts))
                        recorded = name.recorded_at_utc
                        logger.info(
                            "STABLE %s | %.1f s clip | %s s after recording",
                            clip.rel_path,
                            info.duration_s,
                            _delay(recorded, now) or "?",
                        )
                        if args.copy_to is not None:
                            target = args.copy_to / Path(*clip.rel_path.parts)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(root / Path(*clip.rel_path.parts), target)
                        writer.writerow(
                            {
                                "clip": str(clip.rel_path),
                                "camera": name.camera or "",
                                "recorded_at_utc": recorded.isoformat() if recorded else "",
                                "first_seen_utc": state.first_seen.isoformat(),
                                "stable_utc": now.isoformat(),
                                "first_seen_delay_s": _delay(recorded, state.first_seen),
                                "stable_delay_s": _delay(recorded, now),
                                "size_bytes": clip.size_bytes,
                                "duration_s": f"{info.duration_s:.1f}",
                                "name_parsed": recorded is not None,
                            }
                        )
                        handle.flush()
                first_scan = False
            except ImageError as exc:
                logger.error("%s", exc)
            except KeyboardInterrupt:
                break
            try:
                time.sleep(args.interval)
            except KeyboardInterrupt:
                break
    logger.info("stopped; results in %s", args.csv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
