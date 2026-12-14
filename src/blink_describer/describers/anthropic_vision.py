"""Anthropic Claude describer on keyframes (the Messages API takes images, not video)."""

from __future__ import annotations

import base64
import logging
import os
from typing import Any

import anthropic
from anthropic.types import ContentBlockParam, MessageParam

from blink_describer.config import AnthropicConfig
from blink_describer.describers.base import (
    BaseDescriber,
    DescribeRequest,
    DescriberError,
    RawResponse,
    Usage,
)
from blink_describer.describers.prompt import (
    SYSTEM_PROMPT,
    keyframe_label,
    keyframes_intro,
    reference_intro,
    reference_label,
)
from blink_describer.describers.schema import description_json_schema

logger = logging.getLogger(__name__)


def _jpeg_block(jpeg: bytes) -> ContentBlockParam:
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": base64.standard_b64encode(jpeg).decode("ascii"),
        },
    }


class AnthropicDescriber(BaseDescriber):
    """Sends the same keyframes as the local model, as base64 JPEG image blocks.

    No refusal fallback to another model: in a comparison a silent model switch would
    mix two models' answers, so a refusal is reported as an error instead.
    """

    provider = "anthropic"

    def __init__(
        self,
        name: str,
        config: AnthropicConfig,
        client: anthropic.Anthropic | None = None,
    ) -> None:
        super().__init__(
            name=name,
            model=config.model,
            input_mode="keyframes",
            use_household=config.use_household,
            use_reference_photos=config.use_reference_photos,
        )
        self._config = config
        if client is None:
            api_key = os.environ.get(config.api_key_env)
            if not api_key:
                raise DescriberError(
                    f"{name}: environment variable {config.api_key_env} is not set"
                )
            client = anthropic.Anthropic(api_key=api_key, timeout=config.timeout_s, max_retries=2)
        self._client = client

    def is_available(self) -> bool:
        """Checks that the key works and the model ID exists (free metadata call)."""
        try:
            self._client.models.retrieve(self.model)
        except anthropic.APIError as exc:
            logger.warning("%s: model %r not usable: %s", self.name, self.model, exc)
            return False
        return True

    def _content(self, request: DescribeRequest) -> list[ContentBlockParam]:
        frames = request.keyframes
        photos = request.context.reference_photos
        content: list[ContentBlockParam] = []
        if photos:
            content.append({"type": "text", "text": reference_intro(request.context)})
            for index, photo in enumerate(photos):
                content.append({"type": "text", "text": reference_label(index, len(photos))})
                content.append(_jpeg_block(photo))
        content.append({"type": "text", "text": keyframes_intro(request.context, frames)})
        for index, frame in enumerate(frames):
            content.append({"type": "text", "text": keyframe_label(index, len(frames), frame)})
            content.append(_jpeg_block(frame.jpeg))
        return content

    def _call(self, request: DescribeRequest) -> RawResponse:
        cfg = self._config
        output_config: dict[str, Any] = {}
        if cfg.effort is not None:
            output_config["effort"] = cfg.effort
        if cfg.structured_output:
            output_config["format"] = {"type": "json_schema", "schema": description_json_schema()}
        extra: dict[str, Any] = {"output_config": output_config} if output_config else {}
        messages: list[MessageParam] = [{"role": "user", "content": self._content(request)}]
        try:
            response = self._client.messages.create(
                model=self.model,
                max_tokens=cfg.max_tokens,
                system=SYSTEM_PROMPT,
                messages=messages,
                **extra,
            )
        except anthropic.APIError as exc:
            raise DescriberError(f"{type(exc).__name__}: {exc}") from exc

        usage = Usage(
            # Thinking is billed as output and already counted in output_tokens.
            input_tokens=response.usage.input_tokens or 0,
            output_tokens=response.usage.output_tokens or 0,
        )
        if response.stop_reason == "refusal":
            raise DescriberError("the model declined the request (stop_reason refusal)")
        text = "".join(block.text for block in response.content if block.type == "text")
        if response.stop_reason == "max_tokens" and not text:
            raise DescriberError("max_tokens reached before any answer: raise max_tokens")
        return RawResponse(text=text, usage=usage)

    def _cost_usd(self, usage: Usage) -> float:
        cfg = self._config
        return (
            usage.input_tokens * cfg.price_input_per_mtok
            + usage.output_tokens * cfg.price_output_per_mtok
        ) / 1_000_000
