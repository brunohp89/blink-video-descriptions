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
    assert reference_photos_for(config).photos == ()  # none configured in the example
    from blink_describer.config import ReferencePhotosConfig

    config = config.model_copy(update={"reference_photos": ReferencePhotosConfig(
        description="our dog", files=[big_photo], max_width=300)})  # fmt: skip
    refs = reference_photos_for(config)
    assert len(refs.photos) == 1 and refs.description == "our dog" and refs.name is None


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
    assert not config.describers["gemini_flash_lite_video"].use_reference_photos
    plain = compare_models.estimate_cost(config, "claude_haiku_frames_ref", 100)
    config = config.model_copy(update={"reference_photos": ReferencePhotosConfig(
        files=[big_photo, big_photo, big_photo])})  # fmt: skip
    with_photos = compare_models.estimate_cost(config, "claude_haiku_frames_ref", 100)
    assert plain is not None and with_photos is not None and with_photos > plain
    assert isinstance(config.describers["lmstudio_pc"], OpenAICompatibleConfig)


def test_named_pet_in_prompt_and_comment_check() -> None:
    named = replace(CONTEXT, reference_name="Oliver")
    text = reference_intro(named)
    assert 'call it Oliver in the summary (e.g. "Oliver attraversa il prato")' in text
    assert "still list its species in animals" in text and "never Oliver" in text
    assert "Its name is" not in reference_intro(CONTEXT)

    from tests.test_compare_models import _record

    assert compare_models.note_issues(_record("era Oliver"), pet_name="Oliver") == [
        "il commento cita Oliver ma il campo animali è vuoto"
    ]
    assert (
        compare_models.note_issues(_record("era Oliver", animals=("dog",)), pet_name="Oliver") == []
    )
    assert compare_models.note_issues(_record("non era Oliver"), pet_name="Oliver") == []


def test_name_report_counts_right_and_wrong_names() -> None:
    from blink_describer.describers.base import DescribeResult
    from blink_describer.describers.schema import parse_description
    from blink_describer.evaluation import ClipLabel

    def result(summary: str, animals: list[str]) -> DescribeResult:
        desc = parse_description(json.dumps({**ANSWER, "summary": summary, "animals": animals}))
        return DescribeResult("m", "p", "x", "video", desc, None, None, 1, 1)

    dog = ClipLabel("a", 0, 0, frozenset({"dog"}), frozenset(), False, False)
    empty = ClipLabel("b", 0, 0, frozenset(), frozenset(), False, False)
    rows = [
        ("m", dog, result("Oliver attraversa il prato.", ["dog"])),
        ("m", dog, result("Un gatto attraversa il prato.", ["cat"])),
        ("m", empty, result("Oliver sul vialetto.", ["dog"])),
    ]
    lines = compare_models.name_report(rows, "Oliver")
    assert "named on 1/2 clips with a dog · on clips without a dog 1" in lines[1]
    assert compare_models.name_report(rows, None) == []
