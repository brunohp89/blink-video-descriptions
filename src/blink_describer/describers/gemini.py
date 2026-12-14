"""Google Gemini describer: native video input or the same keyframes as the local model."""

from __future__ import annotations

import logging
import os
import tempfile
import time
from pathlib import Path

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from blink_describer.config import GeminiConfig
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
    video_instruction,
)
from blink_describer.describers.schema import description_json_schema
from blink_describer.media import MediaError, strip_audio

logger = logging.getLogger(__name__)

_MEDIA_RESOLUTION = {
    "low": types.MediaResolution.MEDIA_RESOLUTION_LOW,
    "medium": types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
    "high": types.MediaResolution.MEDIA_RESOLUTION_HIGH,
}
_THINKING_LEVEL = {
    "minimal": types.ThinkingLevel.MINIMAL,
    "low": types.ThinkingLevel.LOW,
    "medium": types.ThinkingLevel.MEDIUM,
    "high": types.ThinkingLevel.HIGH,
}
_UPLOAD_POLL_INTERVAL_S = 1.0
_UPLOAD_MAX_WAIT_S = 120.0


class GeminiDescriber(BaseDescriber):
    provider = "gemini"

    def __init__(
        self,
        name: str,
        config: GeminiConfig,
        strip_audio_track: bool = True,
        client: genai.Client | None = None,
    ) -> None:
        super().__init__(
            name=name,
            model=config.model,
            input_mode=config.input,
            use_household=config.use_household,
            use_reference_photos=config.use_reference_photos,
        )
        self._config = config
        self._strip_audio = strip_audio_track
        if client is None:
            api_key = os.environ.get(config.api_key_env)
            if not api_key:
                raise DescriberError(
                    f"{name}: environment variable {config.api_key_env} is not set"
                )
            client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=int(config.timeout_s * 1000)),
            )
        self._client = client

    def is_available(self) -> bool:
        """Checks that the key works and the model ID exists (cheap metadata call)."""
        try:
            self._client.models.get(model=self.model)
        except genai_errors.APIError as exc:
            logger.warning("%s: model %r not usable: %s", self.name, self.model, exc)
            return False
        return True

    def _generation_config(self) -> types.GenerateContentConfig:
        cfg = self._config
        return types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=cfg.temperature,
            max_output_tokens=cfg.max_output_tokens,
            response_mime_type="application/json",
            response_json_schema=description_json_schema(),
            media_resolution=_MEDIA_RESOLUTION[cfg.media_resolution]
            if cfg.media_resolution
            else None,
            thinking_config=types.ThinkingConfig(thinking_level=_THINKING_LEVEL[cfg.thinking_level])
            if cfg.thinking_level
            else None,
        )

    def _reference_parts(self, request: DescribeRequest) -> list[types.Part]:
        photos = request.context.reference_photos
        if not photos:
            return []
        parts = [types.Part.from_text(text=reference_intro(request.context))]
        for index, photo in enumerate(photos):
            parts.append(types.Part.from_text(text=reference_label(index, len(photos))))
            parts.append(types.Part.from_bytes(data=photo, mime_type="image/jpeg"))
        return parts

    def _keyframe_parts(self, request: DescribeRequest) -> list[types.Part]:
        frames = request.keyframes
        parts = [types.Part.from_text(text=keyframes_intro(request.context, frames))]
        for index, frame in enumerate(frames):
            parts.append(types.Part.from_text(text=keyframe_label(index, len(frames), frame)))
            parts.append(types.Part.from_bytes(data=frame.jpeg, mime_type="image/jpeg"))
        return parts

    def _wait_until_active(self, file: types.File) -> types.File:
        deadline = time.monotonic() + _UPLOAD_MAX_WAIT_S
        while file.state == types.FileState.PROCESSING:
            if time.monotonic() > deadline:
                raise DescriberError(f"uploaded file {file.name} still processing after timeout")
            time.sleep(_UPLOAD_POLL_INTERVAL_S)
            if file.name is None:
                raise DescriberError("uploaded file has no name")
            file = self._client.files.get(name=file.name)
        if file.state == types.FileState.FAILED:
            raise DescriberError(f"file processing failed for {file.name}")
        return file

    def _call(self, request: DescribeRequest) -> RawResponse:
        uploaded: types.File | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="blink-gemini-") as tmp:
                if self.input_mode == "video":
                    video_path = request.clip_path
                    if self._strip_audio:
                        video_path = strip_audio(request.clip_path, Path(tmp) / "video.mp4")
                    metadata = (
                        types.VideoMetadata(fps=self._config.video_fps)
                        if self._config.video_fps
                        else None
                    )
                    if video_path.stat().st_size <= self._config.inline_max_bytes:
                        video_part = types.Part(
                            inline_data=types.Blob(
                                data=video_path.read_bytes(), mime_type="video/mp4"
                            ),
                            video_metadata=metadata,
                        )
                    else:
                        uploaded = self._wait_until_active(
                            self._client.files.upload(
                                file=video_path,
                                config=types.UploadFileConfig(mime_type="video/mp4"),
                            )
                        )
                        video_part = types.Part(
                            file_data=types.FileData(
                                file_uri=uploaded.uri, mime_type=uploaded.mime_type
                            ),
                            video_metadata=metadata,
                        )
                    parts = [
                        video_part,
                        types.Part.from_text(text=video_instruction(request.context)),
                    ]
                else:
                    parts = self._keyframe_parts(request)

                parts = [*self._reference_parts(request), *parts]
                response = self._client.models.generate_content(
                    model=self.model,
                    contents=[types.Content(role="user", parts=parts)],
                    config=self._generation_config(),
                )
        except genai_errors.APIError as exc:
            raise DescriberError(f"{type(exc).__name__} {exc.code}: {exc.message}") from exc
        except MediaError as exc:
            raise DescriberError(f"media preparation failed: {exc}") from exc
        finally:
            if uploaded is not None and uploaded.name is not None:
                try:
                    self._client.files.delete(name=uploaded.name)
                except genai_errors.APIError as exc:
                    logger.warning("could not delete uploaded file %s: %s", uploaded.name, exc)

        usage = Usage()
        meta = response.usage_metadata
        if meta is not None:
            usage = Usage(
                input_tokens=meta.prompt_token_count or 0,
                output_tokens=meta.candidates_token_count or 0,
                thinking_tokens=meta.thoughts_token_count or 0,
            )
        return RawResponse(text=response.text or "", usage=usage)

    def _cost_usd(self, usage: Usage) -> float:
        # Thinking tokens are billed at the output rate.
        cfg = self._config
        return (
            usage.input_tokens * cfg.price_input_per_mtok
            + (usage.output_tokens + usage.thinking_tokens) * cfg.price_output_per_mtok
        ) / 1_000_000
