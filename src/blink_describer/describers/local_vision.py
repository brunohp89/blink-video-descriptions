"""Keyframe describer for OpenAI-compatible servers (LM Studio on the gaming PC, Ollama, ...)."""

from __future__ import annotations

import base64
import logging
import os
import time
from collections.abc import Callable

import httpx
import httpx2
import openai
from openai import OpenAI
from openai.types.chat import (
    ChatCompletionContentPartParam,
    ChatCompletionMessageParam,
)
from openai.types.shared_params import ResponseFormatJSONSchema

from blink_describer.config import OpenAICompatibleConfig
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
from blink_describer.gpu_guard import GpuGuard
from blink_describer.lmstudio import model_loaded

logger = logging.getLogger(__name__)

# Placeholder for servers without authentication: the SDK refuses an empty key.
_NO_AUTH_KEY = "no-key"
# After the PC did not answer, skip it this long: every check of an offline PC waits
# for network timeouts (~6 s), which would delay each clip of a burst.
OFFLINE_RETRY_S = 120.0


class LocalVisionDescriber(BaseDescriber):
    """Sends evenly spaced keyframes as base64 ``image_url`` parts. Always free of charge."""

    provider = "openai_compatible"
    local = True

    def __init__(
        self,
        name: str,
        config: OpenAICompatibleConfig,
        client: OpenAI | None = None,
        gpu_guard: GpuGuard | None = None,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(
            name=name,
            model=config.model,
            input_mode="keyframes",
            use_household=config.use_household,
            use_reference_photos=config.use_reference_photos,
        )
        self._config = config
        api_key = os.environ.get(config.api_key_env) if config.api_key_env else None
        self._api_key = api_key
        if client is None:
            if config.api_key_env and not api_key:
                logger.warning("%s: %s is not set, calling without auth", name, config.api_key_env)
            client = OpenAI(
                base_url=config.base_url,
                api_key=api_key or _NO_AUTH_KEY,
                timeout=config.timeout_s,
                max_retries=0,
            )
        self._client = client
        if gpu_guard is None and config.gpu_guard is not None:
            gpu_guard = GpuGuard(config.gpu_guard)
        self._gpu_guard = gpu_guard
        self._http = http_client or httpx.Client()
        self._clock = clock
        self._offline_until = 0.0  # clock value until which the PC is taken as offline

    def is_available(self) -> bool:
        """True if the GPU is free for us and the server lists the configured model.

        The GPU guard (if configured) runs first, so no inference is sent to LM Studio
        while the PC is gaming; LM Studio is only asked whether the model is loaded,
        which decides how much free VRAM is required. With JIT loading the model list
        contains downloaded models, so a positive answer does not mean the model is
        already in VRAM. A PC that did not answer is not asked again for
        ``OFFLINE_RETRY_S`` seconds.
        """
        now = self._clock()
        if now < self._offline_until:
            logger.info(
                "%s skipped: PC offline, next check in %.0f s", self.name, self._offline_until - now
            )
            return False
        health_timeout = httpx.Timeout(
            self._config.health_timeout_s, connect=self._config.connect_timeout_s
        )
        if self._gpu_guard is not None:
            loaded = model_loaded(
                self._http,
                self._config.base_url,
                self.model,
                self._api_key,
                health_timeout,
            )
            verdict = self._gpu_guard.check(model_loaded=loaded)
            if not verdict.allowed:
                logger.warning("%s skipped: %s", self.name, verdict.reason)
                if not verdict.reachable:
                    self._offline_until = now + OFFLINE_RETRY_S
                return False
            logger.info("%s: %s", self.name, verdict.reason)
        try:
            list_timeout = httpx2.Timeout(  # the OpenAI SDK's own httpx
                self._config.health_timeout_s, connect=self._config.connect_timeout_s
            )
            page = self._client.with_options(timeout=list_timeout).models.list()
        except openai.OpenAIError as exc:
            logger.warning("%s unreachable at %s: %s", self.name, self._config.base_url, exc)
            if isinstance(exc, openai.APIConnectionError):
                self._offline_until = now + OFFLINE_RETRY_S
            return False
        model_ids = {model.id for model in page.data}
        if self.model not in model_ids:
            logger.warning(
                "%s: model %r not listed by the server (available: %s)",
                self.name,
                self.model,
                ", ".join(sorted(model_ids)) or "none",
            )
            return False
        return True

    def _messages(self, request: DescribeRequest) -> list[ChatCompletionMessageParam]:
        frames = request.keyframes
        photos = request.context.reference_photos
        content: list[ChatCompletionContentPartParam] = []
        if photos:
            content.append({"type": "text", "text": reference_intro(request.context)})
            for index, photo in enumerate(photos):
                encoded = base64.b64encode(photo).decode("ascii")
                content.append({"type": "text", "text": reference_label(index, len(photos))})
                content.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}
                )
        content.append({"type": "text", "text": keyframes_intro(request.context, frames)})
        for index, frame in enumerate(frames):
            encoded = base64.b64encode(frame.jpeg).decode("ascii")
            content.append({"type": "text", "text": keyframe_label(index, len(frames), frame)})
            content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}
            )
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]

    def _call(self, request: DescribeRequest) -> RawResponse:
        response_format: ResponseFormatJSONSchema | openai.Omit = openai.omit
        if self._config.structured_output:
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": "clip_description",
                    "schema": description_json_schema(),
                    "strict": True,
                },
            }
        try:
            completion = self._client.chat.completions.create(
                model=self.model,
                messages=self._messages(request),
                temperature=self._config.temperature,
                max_tokens=self._config.max_tokens,
                response_format=response_format,
                extra_body=self._config.extra_body,
            )
        except openai.OpenAIError as exc:
            raise DescriberError(f"{type(exc).__name__}: {exc}") from exc

        if not completion.choices:
            raise DescriberError("empty choices in completion")
        text = completion.choices[0].message.content or ""
        usage = Usage()
        if completion.usage is not None:
            usage = Usage(
                input_tokens=completion.usage.prompt_tokens,
                output_tokens=completion.usage.completion_tokens,
            )
        return RawResponse(text=text, usage=usage)
