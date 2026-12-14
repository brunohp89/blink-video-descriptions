from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2

from blink_describer.config import AnthropicConfig
from blink_describer.describers.anthropic_vision import AnthropicDescriber
from blink_describer.describers.base import DescribeRequest
from blink_describer.describers.prompt import ClipContext
from blink_describer.media import Keyframe

ANSWER = {
    "summary": "Un cane bassotto attraversa il prato.",
    "people_count": 0,
    "people_indoor_visible": 0,
    "vehicles": [],
    "animals": ["dog"],
    "package": False,
    "activity": "passing",
    "unusual": False,
    "confidence": 0.9,
}
REQUEST = DescribeRequest(
    clip_path=Path("clip.mp4"),
    context=ClipContext(camera="Deck", location="terrazza", recorded_at_local=None, duration_s=8),
    keyframes=[
        Keyframe(timestamp_s=1.0, jpeg=b"\xff\xd8a"),
        Keyframe(timestamp_s=5.0, jpeg=b"\xff\xd8b"),
    ],
)


@dataclass
class FakeMessages:
    replies: list[Any]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@dataclass
class FakeModels:
    missing: bool = False

    def retrieve(self, model: str) -> Any:
        if self.missing:
            request = httpx2.Request("GET", "https://api.anthropic.com/v1/models/x")
            raise anthropic.NotFoundError(
                "not found", response=httpx2.Response(404, request=request), body=None
            )
        return SimpleNamespace(id=model)


def _reply(text: str, stop: str = "end_turn", out: int = 300) -> Any:
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
        usage=SimpleNamespace(input_tokens=4000, output_tokens=out),
        stop_reason=stop,
    )


def _describer(replies: list[Any], **cfg: Any) -> tuple[AnthropicDescriber, FakeMessages]:
    config = AnthropicConfig(
        kind="anthropic", model="claude-haiku-5-5", price_input_per_mtok=0.10,
        price_output_per_mtok=0.50, **cfg,
    )  # fmt: skip
    messages = FakeMessages(replies)
    client = SimpleNamespace(messages=messages, models=FakeModels())
    return AnthropicDescriber("claude_haiku_frames", config, client=client), messages  # type: ignore[arg-type]


def test_sends_keyframes_as_images_and_costs_output_with_thinking() -> None:
    describer, messages = _describer([_reply(json.dumps(ANSWER))])
    result = describer.describe(REQUEST)
    assert result.ok and result.description is not None
    assert result.description.animals == ["dog"]
    call = messages.calls[0]
    assert call["model"] == "claude-haiku-5-5" and "JSON" in call["system"]
    content = call["messages"][0]["content"]
    images = [b for b in content if b["type"] == "image"]
    assert len(images) == 2 and images[0]["source"]["media_type"] == "image/jpeg"
    assert call["output_config"] == {"effort": "low"}  # no schema unless asked
    assert "temperature" not in call
    assert abs(result.cost_usd - (4000 * 0.10 + 300 * 0.50) / 1e6) < 1e-12


def test_structured_output_and_default_effort() -> None:
    describer, messages = _describer(
        [_reply(json.dumps(ANSWER))], effort=None, structured_output=True
    )
    describer.describe(REQUEST)
    fmt = messages.calls[0]["output_config"]
    assert "effort" not in fmt and fmt["format"]["type"] == "json_schema"


def test_refusal_and_errors_are_failures_not_fallbacks() -> None:
    describer, _ = _describer([_reply("", stop="refusal")])
    result = describer.describe(REQUEST)
    assert not result.ok and "refusal" in (result.error or "")

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    describer, _ = _describer([anthropic.APIConnectionError(request=request)])
    result = describer.describe(REQUEST)
    assert not result.ok and "APIConnectionError" in (result.error or "")

    describer, _ = _describer([_reply("", stop="max_tokens", out=4096)])
    assert "max_tokens" in (describer.describe(REQUEST).error or "")


def test_invalid_json_is_retried_once() -> None:
    describer, messages = _describer([_reply("not json"), _reply(json.dumps(ANSWER))])
    result = describer.describe(REQUEST)
    assert result.ok and result.attempts == 2 and len(messages.calls) == 2


def test_availability_checks_the_model() -> None:
    describer, _ = _describer([])
    assert describer.is_available()
    describer, _ = _describer([])
    describer._client.models.missing = True  # type: ignore[attr-defined]
    assert not describer.is_available()


def test_credit_used_up_pauses_the_describer_then_it_is_tried_again() -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    out_of_credit = anthropic.BadRequestError(
        "Error code: 400 - Your credit balance is too low to access the Anthropic API.",
        response=httpx2.Response(400, request=request),
        body=None,
    )
    clock = [1000.0]
    config = AnthropicConfig(
        kind="anthropic", model="claude-sonnet-5-5", price_input_per_mtok=2,
        price_output_per_mtok=10, pause_after_credit_error_h=12,
    )  # fmt: skip
    models = FakeModels()
    retrieved: list[str] = []
    original = models.retrieve

    def retrieve(model: str) -> Any:
        retrieved.append(model)
        return original(model)

    models.retrieve = retrieve  # type: ignore[method-assign]
    messages = FakeMessages([out_of_credit, _reply(json.dumps(ANSWER))])
    client = SimpleNamespace(messages=messages, models=models)
    describer = AnthropicDescriber("claude", config, client=client, clock=lambda: clock[0])  # type: ignore[arg-type]

    assert describer.is_available() and describer.is_available()
    assert len(retrieved) == 1  # checked once, not on every clip
    result = describer.describe(REQUEST)
    assert not result.ok and "credit balance" in (result.error or "")
    assert not describer.is_available()  # the chain goes on to the next describer
    clock[0] += 11 * 3600
    assert not describer.is_available()
    clock[0] += 2 * 3600  # after 12 h it is tried again (e.g. after a top-up)
    assert describer.is_available() and describer.describe(REQUEST).ok


def test_other_errors_do_not_pause() -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    overloaded = anthropic.InternalServerError(
        "overloaded", response=httpx2.Response(529, request=request), body=None
    )
    describer, _ = _describer([overloaded])
    assert not describer.describe(REQUEST).ok
    assert describer.is_available()
