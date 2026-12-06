"""Copy clips saved from the Blink app into the Sync Module 2 folder layout.

The Blink app names saved clips ``<camera>_<YYYY-MM-DD>T<HH>_<MM>_<SS>.mp4``. Phase 0a
expects the SM2 layout ``blink/YY-MM/YY-MM-DD/HH-MM-SS_<camera>_<seq>.mp4`` with the
time in UTC. This script copies (never moves) the clips into that layout, converting
the time from the local time zone to UTC unless ``--names-are-utc`` is given.

Usage::

    uv run python experiments/import_app_clips.py --src "G:\\Il mio Drive\\Blink" \\
        --dest C:\\Users\\bruno\\blink-sample --dry-run
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_APP_NAME_RE = re.compile(
    r"^(?P<camera>.+)_(?P<date>\d{4}-\d{2}-\d{2})T(?P<h>\d{2})_(?P<m>\d{2})_(?P<s>\d{2})\.mp4$",
    re.IGNORECASE,
)
# Sequence numbers for imported clips start here, away from the SM2's own counters.
_FIRST_SEQUENCE = 901


@dataclass(frozen=True)
class AppClip:
    path: Path
    camera: str
    recorded_at_utc: datetime


@dataclass(frozen=True)
class PlannedCopy:
    source: Path
    target: PurePosixPath  # relative to the destination folder


def parse_app_name(path: Path, tz: ZoneInfo, names_are_utc: bool) -> AppClip | None:
    match = _APP_NAME_RE.match(path.name)
    if match is None:
        return None
    naive = datetime.fromisoformat(f"{match['date']}T{match['h']}:{match['m']}:{match['s']}")
    aware = naive.replace(tzinfo=UTC) if names_are_utc else naive.replace(tzinfo=tz)
    return AppClip(path=path, camera=match["camera"], recorded_at_utc=aware.astimezone(UTC))


def plan(clips: Sequence[AppClip]) -> list[PlannedCopy]:
    """SM2-style relative targets, with per-camera sequence numbers in time order."""
    counters: dict[str, int] = defaultdict(lambda: _FIRST_SEQUENCE)
    planned: list[PlannedCopy] = []
    for clip in sorted(clips, key=lambda c: (c.recorded_at_utc, c.camera)):
        seq = counters[clip.camera]
        counters[clip.camera] += 1
        ts = clip.recorded_at_utc
        target = PurePosixPath(
            "blink",
            f"{ts:%y-%m}",
            f"{ts:%y-%m-%d}",
            f"{ts:%H-%M-%S}_{clip.camera}_{seq:03d}.mp4",
        )
        planned.append(PlannedCopy(source=clip.path, target=target))
    return planned


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--src", type=Path, required=True, help="folder with app-saved clips")
    parser.add_argument("--dest", type=Path, required=True, help="Phase 0a sample folder")
    parser.add_argument("--timezone", default="America/New_York")
    parser.add_argument(
        "--names-are-utc",
        action="store_true",
        help="the times in the app file names are already UTC (default: local time)",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the plan, copy nothing")
    args = parser.parse_args(argv)

    try:
        tz = ZoneInfo(args.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        print(f"Unknown time zone: {args.timezone}", file=sys.stderr)
        return 2
    src: Path = args.src.expanduser().resolve()
    dest: Path = args.dest.expanduser().resolve()
    if not src.is_dir():
        print(f"Source folder not found: {src}", file=sys.stderr)
        return 2
    if dest == src or src in dest.parents:
        print("--dest must not be inside --src", file=sys.stderr)
        return 2

    clips: list[AppClip] = []
    for path in sorted(src.iterdir()):
        if path.suffix.lower() != ".mp4" or not path.is_file():
            continue
        clip = parse_app_name(path, tz, args.names_are_utc)
        if clip is None:
            print(f"SKIP (name not recognised): {path.name}")
            continue
        clips.append(clip)

    copied = skipped = 0
    for item in plan(clips):
        target = dest / Path(*item.target.parts)
        line = f"{item.source.name}  ->  {item.target}"
        if target.exists():
            print(f"EXISTS, not overwritten: {line}")
            skipped += 1
            continue
        print(("PLAN " if args.dry_run else "COPY ") + line)
        if not args.dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item.source, target)
            copied += 1
    if args.dry_run:
        print(f"\n{len(clips)} clips recognised, {len(clips) - skipped} would be copied.")
    else:
        print(f"\n{len(clips)} clips recognised, {copied} copied, {skipped} already present.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
