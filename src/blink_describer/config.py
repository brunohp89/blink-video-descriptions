"""Typed configuration loaded from ``config.yaml``.

Secrets never live in this file: describers reference environment variable names
(``api_key_env``) and the values come from ``.env`` or the process environment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class ConfigError(RuntimeError):
    """Raised when the configuration file is missing or invalid."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MediaConfig(_StrictModel):
    """How clips are turned into model input."""

    keyframes: int = Field(default=6, ge=1, le=16)
    keyframe_max_width: int = Field(default=768, ge=128, le=2048)
    # ffmpeg MJPEG quality scale: 2 (best) .. 31 (worst).
    keyframe_jpeg_quality: int = Field(default=4, ge=2, le=31)
    strip_audio: bool = True


class OpenAICompatibleConfig(_StrictModel):
    """LM Studio, Ollama or any server exposing the OpenAI chat completions API."""

    kind: Literal["openai_compatible"]
    base_url: str
    model: str
    api_key_env: str | None = "LMSTUDIO_API_KEY"
    timeout_s: float = Field(default=180.0, gt=0)
    health_timeout_s: float = Field(default=5.0, gt=0)
    temperature: float = Field(default=0.2, ge=0, le=2)
    max_tokens: int = Field(default=1024, ge=64)
    # Send the JSON schema as ``response_format``. Disable for servers that reject it.
    structured_output: bool = True


class GeminiConfig(_StrictModel):
    """Google Gemini API (AI Studio key, paid tier only)."""

    kind: Literal["gemini"]
    model: str
    input: Literal["video", "keyframes"]
    api_key_env: str = "GEMINI_API_KEY"
    timeout_s: float = Field(default=120.0, gt=0)
    temperature: float = Field(default=0.2, ge=0, le=2)
    # Thinking tokens count against this limit on Gemini 3.x models.
    max_output_tokens: int = Field(default=2048, ge=64)
    video_fps: float | None = Field(default=None, gt=0, le=24)
    media_resolution: Literal["low", "medium", "high"] | None = None
    thinking_level: Literal["minimal", "low", "medium", "high"] | None = None
    # Videos up to this size are sent inline; larger ones go through the Files API.
    inline_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1)
    price_input_per_mtok: float = Field(ge=0)
    price_output_per_mtok: float = Field(ge=0)
    pricing_verified: bool = False


DescriberConfig = Annotated[OpenAICompatibleConfig | GeminiConfig, Field(discriminator="kind")]


class CloudConfig(_StrictModel):
    # Home footage is personal data: cloud describers refuse to run until the user
    # confirms the API key belongs to a paid (billing-enabled) project.
    paid_tier_confirmed: bool = False


class Phase0aConfig(_StrictModel):
    backends: list[str] = Field(min_length=1)


class AppConfig(_StrictModel):
    timezone: str = "America/New_York"
    cameras: dict[str, str] = Field(default_factory=dict)
    media: MediaConfig = Field(default_factory=MediaConfig)
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    describers: dict[str, DescriberConfig] = Field(min_length=1)
    phase0a: Phase0aConfig

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"unknown time zone {value!r} (or no time zone database: install tzdata)"
            ) from exc
        return value

    @model_validator(mode="after")
    def _backends_exist(self) -> Self:
        missing = [name for name in self.phase0a.backends if name not in self.describers]
        if missing:
            raise ValueError(f"phase0a.backends not defined under describers: {missing}")
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def camera_location(self, camera: str | None) -> str | None:
        if camera is None:
            return None
        return self.cameras.get(camera) or self.cameras.get(camera.lower())


def load_config(path: Path) -> AppConfig:
    """Read and validate a YAML configuration file."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration in {path}:\n{exc}") from exc
