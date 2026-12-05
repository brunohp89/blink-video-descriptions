from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

VALID_JSON = (
    '{"summary": "Un corriere lascia un pacco davanti alla porta.", "people_count": 1, '
    '"people_indoor_visible": 0, '
    '"vehicles": ["Van"], "animals": [], "package": true, "activity": "delivery", '
    '"unusual": false, "confidence": 0.9}'
)


@pytest.fixture(scope="session")
def synthetic_clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A 4 s 320x240 clip with an audio track, stored in an SM2-like folder layout."""
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg/ffprobe not installed")
    folder = tmp_path_factory.mktemp("blink") / "blink" / "26-11" / "26-11-24"
    folder.mkdir(parents=True)
    clip = folder / "21-14-05_front_001.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x240:rate=10:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=4",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(clip),
        ],
        check=True,
    )
    return clip
