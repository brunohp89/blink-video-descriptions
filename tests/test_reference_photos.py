from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from experiments import compare_models
from google import genai

from blink_describer.config import GeminiConfig, OpenAICompatibleConfig, load_config
from blink_describer.describers.base import DescribeRequest
from blink_describer.describers.gemini import GeminiDescriber
from blink_describer.describers.prompt import (
    ClipContext,
    load_reference_photos,
    reference_intro,
    reference_photos_for,
)
from blink_describer.media import Keyframe
from tests.test_anthropic_vision import ANSWER, _describer, _reply
from tests.test_describers import _FakeClient, _local

ROOT = Path(__file__).resolve().parents[1]
PHOTOS = (b"\xff\xd8dog-day", b"\xff\xd8dog-night")
CONTEXT = ClipContext(
    camera="Deck", location="terrazza", recorded_at_local=None, duration_s=8,
    reference_photos=PHOTOS, reference_description="our dog, a small dachshund",
)  # fmt: skip
REQUEST = DescribeRequest(
    clip_path=Path("clip.mp4"), context=CONTEXT,
    keyframes=[
        Keyframe(timestamp_s=1.0, jpeg=b"\xff\xd8f1"),
        Keyframe(timestamp_s=4.0, jpeg=b"\xff\xd8f2"),
    ],
)  # fmt: skip


@pytest.fixture(scope="module")
def big_photo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    path = tmp_path_factory.mktemp("ref") / "dog.png"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1600x1200",
         "-frames:v", "1", str(path)],
        check=True,
    )  # fmt: skip
    return path


def test_photos_are_shrunk_and_missing_ones_skipped(big_photo: Path, tmp_path: Path) -> None:
    photos = load_reference_photos([big_photo, tmp_path / "missing.jpg"], max_width=256)
    assert len(photos) == 1 and photos[0][:2] == b"\xff\xd8"
    width = int.from_bytes(photos[0][photos[0].find(b"\xff\xc0") + 7 :][:2], "big")
    assert width == 256  # SOF0 marker: frame width

    config = load_config(ROOT / "config.example.yaml")
    assert reference_photos_for(config) == ((), None)  # none configured in the example
    from blink_describer.config import ReferencePhotosConfig

    config = config.model_copy(update={"reference_photos": ReferencePhotosConfig(
        description="our dog", files=[big_photo], max_width=300)})  # fmt: skip
    loaded, description = reference_photos_for(config)
    assert len(loaded) == 1 and description == "our dog"


def test_intro_says_the_photos_are_not_the_clip() -> None:
    text = reference_intro(CONTEXT)
    assert "our dog, a small dachshund" in text and "NOT part of the clip" in text
    assert "Never report it unless it is clearly visible" in text


def _gemini(use: bool) -> tuple[GeminiDescriber, _FakeClient]:
    fake = _FakeClient()
    config = GeminiConfig.model_validate({
        "kind": "gemini", "model": "gemini-4-hydrogen", "input": "keyframes",
        "price_input_per_mtok": 1.5, "price_output_per_mtok": 7.5, "use_reference_photos": use,
    })  # fmt: skip
    return GeminiDescriber("g", config, client=cast(genai.Client, fake)), fake


def test_gemini_sends_photos_first_only_when_enabled() -> None:
    describer, fake = _gemini(True)
    describer.describe(REQUEST)
    parts = fake.models.calls[0]["contents"][0].parts
    assert "Reference photos of our dog" in (parts[0].text or "")
    assert parts[2].inline_data is not None and parts[2].inline_data.data == PHOTOS[0]
    images = [p.inline_data.data for p in parts if p.inline_data is not None]
    assert images == [*PHOTOS, b"\xff\xd8f1", b"\xff\xd8f2"]

    describer, fake = _gemini(False)
    describer.describe(REQUEST)
    parts = fake.models.calls[0]["contents"][0].parts
    assert not any("Reference photo" in (p.text or "") for p in parts)
    assert sum(p.inline_data is not None for p in parts) == 2


def test_claude_and_local_send_photos_before_the_frames() -> None:
    describer, messages = _describer([_reply(json.dumps(ANSWER))], use_reference_photos=True)
    describer.describe(REQUEST)
    content = messages.calls[0]["messages"][0]["content"]
    assert content[0]["type"] == "text" and "Reference photos" in content[0]["text"]
    assert sum(b["type"] == "image" for b in content) == 4

    captured: list[dict[str, Any]] = []
    local = _local([json.dumps(ANSWER)], captured)
    local.use_reference_photos = True
    local.describe(REQUEST)
    parts = captured[0]["body"]["messages"][1]["content"]
    assert "Reference photos" in parts[0]["text"]
    assert sum(p["type"] == "image_url" for p in parts) == 4

    plain: list[dict[str, Any]] = []
    local = _local([json.dumps(ANSWER)], plain)  # flag off: photos dropped
    local.describe(replace(REQUEST))
    parts = plain[0]["body"]["messages"][1]["content"]
    assert sum(p["type"] == "image_url" for p in parts) == 2


def test_example_ref_backends_and_cost_estimate(big_photo: Path) -> None:
    from blink_describer.config import ReferencePhotosConfig

    config = load_config(ROOT / "config.example.yaml")
    assert config.describers["gemini_hydrogen_video_ref"].use_reference_photos
    assert not config.describers["gemini_hydrogen_video"].use_reference_photos
    plain = compare_models.estimate_cost(config, "claude_haiku_frames_ref", 100)
    config = config.model_copy(update={"reference_photos": ReferencePhotosConfig(
        files=[big_photo, big_photo, big_photo])})  # fmt: skip
    with_photos = compare_models.estimate_cost(config, "claude_haiku_frames_ref", 100)
    assert plain is not None and with_photos is not None and with_photos > plain
    assert isinstance(config.describers["lmstudio_pc"], OpenAICompatibleConfig)
