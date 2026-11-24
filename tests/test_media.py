from __future__ import annotations

from pathlib import Path

import pytest

from blink_describer.media import (
    MediaError,
    extract_keyframes,
    keyframe_timestamps,
    probe,
    strip_audio,
)


def test_keyframe_timestamps_are_centred() -> None:
    assert keyframe_timestamps(10.0, 4) == [1.25, 3.75, 6.25, 8.75]


@pytest.mark.parametrize(("duration", "count"), [(0.0, 3), (10.0, 0)])
def test_keyframe_timestamps_reject_bad_input(duration: float, count: int) -> None:
    with pytest.raises(ValueError, match="must be"):
        keyframe_timestamps(duration, count)


def test_probe(synthetic_clip: Path) -> None:
    info = probe(synthetic_clip)
    assert info.duration_s == pytest.approx(4.0, abs=0.2)
    assert (info.width, info.height) == (320, 240)
    assert info.has_audio


def test_extract_keyframes_downscales(synthetic_clip: Path) -> None:
    frames = extract_keyframes(synthetic_clip, 4.0, count=3, max_width=160)
    assert len(frames) == 3
    assert all(f.jpeg.startswith(b"\xff\xd8") for f in frames)
    assert [f.timestamp_s for f in frames] == [0.67, 2.0, 3.33]


def test_strip_audio(synthetic_clip: Path, tmp_path: Path) -> None:
    out = strip_audio(synthetic_clip, tmp_path / "silent.mp4")
    assert not probe(out).has_audio


def test_probe_rejects_garbage(tmp_path: Path) -> None:
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video")
    with pytest.raises(MediaError):
        probe(bad)
