"""Describer protocol, result types and the shared call/validate/retry template."""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, Protocol

from blink_describer.describers.prompt import ClipContext
from blink_describer.describers.schema import (
    ClipDescription,
    InvalidDescriptionError,
    parse_description,
)
from blink_describer.media import Keyframe

logger = logging.getLogger(__name__)

InputMode = Literal["video", "keyframes"]


class DescriberError(RuntimeError):
    """Transport or provider failure (network, auth, quota, server error)."""


@dataclass(frozen=True)
class DescribeRequest:
    clip_path: Path
    context: ClipContext
    keyframes: Sequence[Keyframe] = ()


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            thinking_tokens=self.thinking_tokens + other.thinking_tokens,
        )


@dataclass(frozen=True)
class RawResponse:
    text: str
    usage: Usage


@dataclass(frozen=True)
class DescribeResult:
    backend: str
    provider: str
    model: str
    input_mode: InputMode
    description: ClipDescription | None
    raw_text: str | None
    error: str | None
    attempts: int
    latency_ms: int
    usage: Usage = field(default_factory=Usage)
    cost_usd: float = 0.0

    @property
    def ok(self) -> bool:
        return self.description is not None


class Describer(Protocol):
    name: str
    provider: str
    model: str
    input_mode: InputMode
    local: bool  # runs on own hardware, free of charge

    def is_available(self) -> bool: ...

    def describe(self, request: DescribeRequest) -> DescribeResult: ...


class BaseDescriber(ABC):
    """Template: call the backend, validate JSON, retry once on invalid output.

    Transport errors are not retried here: in production the job queue owns retries
    and backoff, and in experiments a failure should stay visible.
    """

    provider: str
    local: bool = False
    max_attempts: int = 2

    def __init__(
        self,
        name: str,
        model: str,
        input_mode: InputMode,
        use_household: bool = True,
        use_reference_photos: bool = False,
    ) -> None:
        self.name = name
        self.model = model
        self.input_mode: InputMode = input_mode
        # Whether the household pet notes are passed to this model. Flash-Lite started
        # reporting the household dog on empty clips when given them (Phase 0a round 5).
        self.use_household = use_household
        # Whether the household's reference photos are sent before the clip.
        self.use_reference_photos = use_reference_photos

    @abstractmethod
    def is_available(self) -> bool: ...

    @abstractmethod
    def _call(self, request: DescribeRequest) -> RawResponse: ...

    def _cost_usd(self, usage: Usage) -> float:
        return 0.0

    def describe(self, request: DescribeRequest) -> DescribeResult:
        if self.input_mode == "keyframes" and not request.keyframes:
            raise ValueError(f"{self.name} needs keyframes but the request has none")
        if not self.use_household and request.context.household:
            request = replace(request, context=replace(request.context, household=None))
        if not self.use_reference_photos and request.context.reference_photos:
            request = replace(request, context=replace(request.context, reference_photos=()))

        started = time.perf_counter()
        usage = Usage()
        raw_text: str | None = None
        error: str | None = None
        description: ClipDescription | None = None
        attempts = 0

        while attempts < self.max_attempts:
            attempts += 1
            try:
                response = self._call(request)
            except DescriberError as exc:
                error = f"provider error: {exc}"
                break
            usage = usage + response.usage
            raw_text = response.text
            try:
                description = parse_description(response.text)
                error = None
                break
            except InvalidDescriptionError as exc:
                error = f"invalid output: {exc}"
                logger.warning(
                    "%s returned invalid output (attempt %d/%d): %s",
                    self.name,
                    attempts,
                    self.max_attempts,
                    exc,
                )

        return DescribeResult(
            backend=self.name,
            provider=self.provider,
            model=self.model,
            input_mode=self.input_mode,
            description=description,
            raw_text=raw_text,
            error=error,
            attempts=attempts,
            latency_ms=round((time.perf_counter() - started) * 1000),
            usage=usage,
            cost_usd=self._cost_usd(usage),
        )
