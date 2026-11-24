"""Structured output returned by every describer."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

Activity = Literal["arriving", "leaving", "passing", "loitering", "delivery", "other", "none"]

NO_ACTIVITY_SUMMARY = "Nessuna attività rilevante."


class InvalidDescriptionError(ValueError):
    """The model output is not valid JSON or does not match the schema."""


class ClipDescription(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: str = Field(min_length=1, max_length=300, description="One Italian sentence.")
    people_count: int = Field(ge=0, le=50)
    vehicles: list[str]
    animals: list[str]
    package: bool
    activity: Activity
    unusual: bool
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("summary")
    @classmethod
    def _strip_summary(cls, value: str) -> str:
        return value.strip()

    @field_validator("vehicles", "animals")
    @classmethod
    def _normalise_tags(cls, value: list[str]) -> list[str]:
        cleaned = [tag.strip().lower() for tag in value if tag.strip()]
        return list(dict.fromkeys(cleaned))


def description_json_schema() -> dict[str, Any]:
    """JSON schema sent to the models (structured output)."""
    return ClipDescription.model_json_schema()


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def parse_description(text: str) -> ClipDescription:
    """Parse model output into a ``ClipDescription``.

    Tolerates Markdown code fences and text around the JSON object, which local
    models sometimes emit even when asked for raw JSON.
    """
    candidate = _FENCE_RE.sub("", text.strip())
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        raise InvalidDescriptionError("no JSON object in model output")
    candidate = candidate[start : end + 1]
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise InvalidDescriptionError(f"invalid JSON: {exc.msg}") from exc
    try:
        return ClipDescription.model_validate(data)
    except ValidationError as exc:
        errors = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise InvalidDescriptionError(f"schema mismatch: {errors}") from exc
