"""ffmpeg/ffprobe helpers: probing, keyframe extraction, audio stripping."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_DEFAULT_TIMEOUT_S = 60.0


class MediaError(RuntimeError):
    """Raised when ffmpeg/ffprobe fail or return unusable output."""


@dataclass(frozen=True)
class VideoInfo:
    duration_s: float
    width: int | None
    height: int | None
    has_audio: bool
    size_bytes: int


@dataclass(frozen=True)
class Keyframe:
    timestamp_s: float
    jpeg: bytes


def _require(binary: str) -> str:
    resolved = shutil.which(binary)
    if resolved is None:
        raise MediaError(f"{binary} not found on PATH")
    return resolved


def _run(args: list[str], timeout_s: float = _DEFAULT_TIMEOUT_S) -> bytes:
    try:
        completed = subprocess.run(args, capture_output=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{Path(args[0]).name} timed out after {timeout_s:.0f}s") from exc
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        raise MediaError(f"{Path(args[0]).name} failed ({completed.returncode}): {stderr[-500:]}")
    return completed.stdout


def probe(path: Path) -> VideoInfo:
    """Return duration, resolution and audio presence. Fails if the file is unreadable."""
    ffprobe = _require("ffprobe")
    out = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
    )
    try:
        data: dict[str, Any] = json.loads(out)
    except json.JSONDecodeError as exc:
        raise MediaError(f"ffprobe returned invalid JSON for {path}") from exc

    streams: list[dict[str, Any]] = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise MediaError(f"no video stream in {path}")
    duration_raw = data.get("format", {}).get("duration") or video.get("duration")
    if duration_raw is None:
        raise MediaError(f"unknown duration for {path}")
    try:
        duration = float(duration_raw)
    except ValueError as exc:
        raise MediaError(f"unknown duration for {path}") from exc
    if duration <= 0:
        raise MediaError(f"non-positive duration for {path}")

    return VideoInfo(
        duration_s=duration,
        width=video.get("width"),
        height=video.get("height"),
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
        size_bytes=path.stat().st_size,
    )


def keyframe_timestamps(duration_s: float, count: int) -> list[float]:
    """Evenly spaced timestamps at the centre of ``count`` equal segments."""
    if count < 1:
        raise ValueError("count must be >= 1")
    if duration_s <= 0:
        raise ValueError("duration_s must be > 0")
    return [duration_s * (i + 0.5) / count for i in range(count)]


def extract_keyframes(
    path: Path,
    duration_s: float,
    count: int,
    max_width: int,
    jpeg_quality: int = 4,
) -> list[Keyframe]:
    """Extract ``count`` JPEG frames evenly spread over the clip, downscaled to ``max_width``."""
    ffmpeg = _require("ffmpeg")
    frames: list[Keyframe] = []
    for ts in keyframe_timestamps(duration_s, count):
        jpeg = _run(
            [
                ffmpeg,
                "-v",
                "error",
                "-ss",
                f"{ts:.3f}",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({max_width},iw)':-2",
                "-q:v",
                str(jpeg_quality),
                "-f",
                "image2",
                "-c:v",
                "mjpeg",
                "pipe:1",
            ]
        )
        if not jpeg:
            raise MediaError(f"no frame extracted at {ts:.2f}s from {path}")
        frames.append(Keyframe(timestamp_s=round(ts, 2), jpeg=jpeg))
    return frames


def reference_jpeg(path: Path, max_width: int, jpeg_quality: int = 4) -> bytes:
    """A photo (JPEG, PNG, WebP...) as a JPEG no wider than ``max_width``."""
    ffmpeg = _require("ffmpeg")
    jpeg = _run(
        [
            ffmpeg, "-v", "error", "-i", str(path), "-frames:v", "1",
            "-vf", f"scale='min({max_width},iw)':-2", "-q:v", str(jpeg_quality),
            "-f", "image2", "-c:v", "mjpeg", "pipe:1",
        ]
    )  # fmt: skip
    if not jpeg:
        raise MediaError(f"could not read the photo {path}")
    return jpeg


def strip_audio(src: Path, dst: Path) -> Path:
    """Copy the first video stream into ``dst`` without audio (no re-encode)."""
    ffmpeg = _require("ffmpeg")
    _run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-i",
            str(src),
            "-map",
            "0:v:0",
            "-c",
            "copy",
            "-an",
            "-movflags",
            "+faststart",
            str(dst),
        ]
    )
    return dst


def make_thumbnail(path: Path, out: Path, at_s: float, max_width: int = 640) -> Path:
    """Save one JPEG frame at ``at_s`` seconds, downscaled to ``max_width``."""
    ffmpeg = _require("ffmpeg")
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.is_symlink():  # never let ffmpeg -y write through a planted link
        out.unlink()
    _run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-ss",
            f"{max(at_s, 0.0):.3f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            f"scale='min({max_width},iw)':-2",
            "-q:v",
            "4",
            str(out),
        ]
    )
    if not out.exists() or out.stat().st_size == 0:
        raise MediaError(f"no thumbnail written for {path}")
    return out
