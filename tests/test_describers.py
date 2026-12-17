from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from google import genai
from google.genai import types
from openai import OpenAI

from blink_describer.config import GeminiConfig, OpenAICompatibleConfig
from blink_describer.describers.base import DescribeRequest
from blink_describer.describers.gemini import GeminiDescriber
from blink_describer.describers.local_vision import LocalVisionDescriber
from blink_describer.describers.prompt import ClipContext
from blink_describer.media import Keyframe
from tests.conftest import VALID_JSON

CONTEXT = ClipContext(camera="front", location="front door", recorded_at_local=None, duration_s=12)
FRAMES = [
    Keyframe(timestamp_s=1.0, jpeg=b"\xff\xd8a"),
    Keyframe(timestamp_s=5.0, jpeg=b"\xff\xd8b"),
]


def _request(path: Path = Path("clip.mp4")) -> DescribeRequest:
    return DescribeRequest(clip_path=path, context=CONTEXT, keyframes=FRAMES)


# --- LM Studio / OpenAI-compatible -------------------------------------------------


def _completion(content: str) -> dict[str, Any]:
    return {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": "gemma",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {"prompt_tokens": 1500, "completion_tokens": 80, "total_tokens": 1580},
    }


def _local(replies: list[str], captured: list[dict[str, Any]]) -> LocalVisionDescriber:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/models"):
            return httpx2.Response(
                200, json={"object": "list", "data": [{"id": "gemma", "object": "model"}]}
            )
        captured.append({"headers": dict(request.headers), "body": json.loads(request.content)})
        return httpx2.Response(200, json=_completion(replies[len(captured) - 1]))

    client = OpenAI(
        base_url="http://pc:1234/v1",
        api_key="secret-token",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    config = OpenAICompatibleConfig(
        kind="openai_compatible", base_url="http://pc:1234/v1", model="gemma"
    )
    return LocalVisionDescriber("lmstudio_pc", config, client=client)


def test_local_vision_sends_keyframes_and_schema() -> None:
    captured: list[dict[str, Any]] = []
    describer = _local([VALID_JSON], captured)
    assert describer.is_available()

    result = describer.describe(_request())

    assert result.ok and result.attempts == 1 and result.cost_usd == 0.0
    assert result.usage.input_tokens == 1500
    body = captured[0]["body"]
    assert captured[0]["headers"]["authorization"] == "Bearer secret-token"
    assert body["response_format"]["type"] == "json_schema"
    user_parts = body["messages"][1]["content"]
    images = [p for p in user_parts if p["type"] == "image_url"]
    assert len(images) == 2
    assert images[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "front door" in user_parts[0]["text"]


def test_local_vision_retries_once_on_invalid_output() -> None:
    captured: list[dict[str, Any]] = []
    result = _local(["not json", VALID_JSON], captured).describe(_request())
    assert result.ok and result.attempts == 2
    assert result.usage.input_tokens == 3000


def test_local_vision_gives_up_after_two_invalid_outputs() -> None:
    captured: list[dict[str, Any]] = []
    result = _local(["nope", "still nope"], captured).describe(_request())
    assert not result.ok and result.attempts == 2
    assert result.error is not None and result.error.startswith("invalid output")
    assert result.raw_text == "still nope"


def test_offline_pc_is_not_asked_again_for_two_minutes() -> None:
    import httpx

    from blink_describer.config import GpuGuardConfig
    from blink_describer.describers.local_vision import OFFLINE_RETRY_S
    from blink_describer.gpu_guard import GpuGuard

    calls: list[str] = []

    def offline(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        raise httpx.ConnectTimeout("no answer", request=request)

    guard = GpuGuard(
        GpuGuardConfig(url="http://pc:8765/status", token_env=None),
        client=httpx.Client(transport=httpx.MockTransport(offline)),
    )
    config = OpenAICompatibleConfig(
        kind="openai_compatible", base_url="http://pc:1234/v1", model="gemma"
    )
    now = [1000.0]
    describer = LocalVisionDescriber(
        "lmstudio_pc",
        config,
        client=_local([], [])._client,
        gpu_guard=guard,
        http_client=httpx.Client(transport=httpx.MockTransport(offline)),
        clock=lambda: now[0],
    )
    assert not describer.is_available()
    assert calls == ["/api/v0/models", "/status"]  # one try each, no second LM Studio path
    now[0] += 30
    assert not describer.is_available()
    assert len(calls) == 2  # the next clips of the burst do not wait
    now[0] += OFFLINE_RETRY_S
    assert not describer.is_available()
    assert len(calls) == 4  # asked again: the PC may be on now


def test_local_model_missing_is_unavailable() -> None:
    describer = _local([], [])
    describer.model = "other-model"
    assert not describer.is_available()


# --- Gemini --------------------------------------------------------------------------


@dataclass
class _FakeModels:
    calls: list[dict[str, Any]] = field(default_factory=list)

    def generate_content(self, **kwargs: Any) -> types.GenerateContentResponse:
        self.calls.append(kwargs)
        return types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(role="model", parts=[types.Part(text=VALID_JSON)])
                )
            ],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=9000, candidates_token_count=200, thoughts_token_count=100
            ),
        )

    def get(self, **kwargs: Any) -> None:
        return None


@dataclass
class _FakeClient:
    models: _FakeModels = field(default_factory=_FakeModels)


def _gemini(input_mode: str) -> tuple[GeminiDescriber, _FakeClient]:
    fake = _FakeClient()
    config = GeminiConfig.model_validate(
        {
            "kind": "gemini",
            "model": "gemini-3.1-flash-lite",
            "input": input_mode,
            "price_input_per_mtok": 0.25,
            "price_output_per_mtok": 1.50,
            "media_resolution": "low",
        }
    )
    describer = GeminiDescriber("g", config, client=cast(genai.Client, fake))
    return describer, fake


def test_gemini_cost_counts_thinking_as_output() -> None:
    describer, _ = _gemini("keyframes")
    result = describer.describe(_request())
    assert result.ok
    # 9000 * 0.25/M + (200 + 100) * 1.50/M
    assert result.cost_usd == pytest.approx(0.00225 + 0.00045)


def test_gemini_keyframes_request() -> None:
    describer, fake = _gemini("keyframes")
    describer.describe(_request())
    call = fake.models.calls[0]
    parts = call["contents"][0].parts
    assert sum(p.inline_data is not None for p in parts) == 2
    config: types.GenerateContentConfig = call["config"]
    assert config.response_mime_type == "application/json"
    assert config.media_resolution == types.MediaResolution.MEDIA_RESOLUTION_LOW
    assert config.thinking_config is None


def test_gemini_video_is_sent_inline_without_audio(synthetic_clip: Path) -> None:
    describer, fake = _gemini("video")
    result = describer.describe(_request(synthetic_clip))
    assert result.ok
    video = fake.models.calls[0]["contents"][0].parts[0]
    assert video.inline_data.mime_type == "video/mp4"
    assert len(video.inline_data.data) < synthetic_clip.stat().st_size


def test_household_notes_reach_the_prompt() -> None:
    from blink_describer.describers.prompt import context_text

    context = ClipContext("Deck", "terrazza", None, 10, household="A small sandy terrier.")
    assert "Household notes: A small sandy terrier." in context_text(context)
    assert "Household notes" not in context_text(CONTEXT)


def test_animal_guide_is_framed_as_identification_only() -> None:
    from dataclasses import replace

    from blink_describer.describers.prompt import context_text

    text = context_text(replace(CONTEXT, animal_guide="- Squirrel: bushy tail.\n"))
    assert "it does not mean any of them is in this clip" in text
    assert text.endswith("- Squirrel: bushy tail.")
    assert "identification guide" not in context_text(CONTEXT)
