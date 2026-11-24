from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from blink_describer.clips import parse_clip_path


def test_full_sm2_path() -> None:
    name = parse_clip_path(Path("blink/26-11/26-11-24/21-14-05_front_door_012.mp4"))
    assert name.camera == "front_door"
    assert name.sequence == 12
    assert name.recorded_at_utc == datetime(2026, 11, 24, 21, 14, 5, tzinfo=UTC)


def test_flat_copy_has_no_date() -> None:
    name = parse_clip_path(Path("21-14-05_driveway_3.MP4"))
    assert name.camera == "driveway"
    assert name.sequence == 3
    assert name.recorded_at_utc is None


def test_unknown_name() -> None:
    name = parse_clip_path(Path("clip.mp4"))
    assert name.camera is None
    assert name.sequence is None
    assert name.recorded_at_utc is None


def test_invalid_time_is_ignored() -> None:
    name = parse_clip_path(Path("blink/26-11/26-11-24/25-99-00_front_1.mp4"))
    assert name.camera == "front"
    assert name.recorded_at_utc is None
