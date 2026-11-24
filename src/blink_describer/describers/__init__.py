"""Describer protocol and implementations (local OpenAI-compatible vision, Gemini)."""

from blink_describer.describers.base import (
    Describer,
    DescribeRequest,
    DescriberError,
    DescribeResult,
    Usage,
)
from blink_describer.describers.prompt import ClipContext
from blink_describer.describers.schema import ClipDescription, InvalidDescriptionError

__all__ = [
    "ClipContext",
    "ClipDescription",
    "DescribeRequest",
    "DescribeResult",
    "Describer",
    "DescriberError",
    "InvalidDescriptionError",
    "Usage",
]
