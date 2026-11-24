"""Parsing of Sync Module 2 clip paths.

Observed layout (to be verified on real hardware in Phase 0b)::

    blink/YY-MM/YY-MM-DD/HH-MM-SS_<camera>_<seq>.mp4   # timestamps in UTC

Clips copied by hand may lose the folder structure, so every field is optional.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_FILE_RE = re.compile(
    r"^(?P<hh>\d{2})-(?P<mi>\d{2})-(?P<ss>\d{2})_(?P<camera>.+)_(?P<seq>\d+)\.mp4$",
    re.IGNORECASE,
)
_DATE_DIR_RE = re.compile(r"^(?P<yy>\d{2})-(?P<mm>\d{2})-(?P<dd>\d{2})$")


@dataclass(frozen=True)
class ClipName:
    camera: str | None
    sequence: int | None
    recorded_at_utc: datetime | None


def parse_clip_path(path: Path) -> ClipName:
    """Extract camera, sequence number and UTC timestamp from a clip path."""
    match = _FILE_RE.match(path.name)
    if match is None:
        return ClipName(camera=None, sequence=None, recorded_at_utc=None)

    camera = match["camera"]
    sequence = int(match["seq"])
    recorded_at: datetime | None = None
    date_match = _DATE_DIR_RE.match(path.parent.name)
    if date_match is not None:
        try:
            recorded_at = datetime(
                2000 + int(date_match["yy"]),
                int(date_match["mm"]),
                int(date_match["dd"]),
                int(match["hh"]),
                int(match["mi"]),
                int(match["ss"]),
                tzinfo=UTC,
            )
        except ValueError:
            recorded_at = None
    return ClipName(camera=camera, sequence=sequence, recorded_at_utc=recorded_at)
