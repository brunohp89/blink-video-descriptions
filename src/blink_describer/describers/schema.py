"""Structured output returned by every describer."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

Activity = Literal["arriving", "leaving", "passing", "loitering", "delivery", "other", "none"]

NO_ACTIVITY_SUMMARY = "Nessuna attività rilevante."

# Italian (and a few loose) names models sometimes return instead of the English tags.
TAG_ALIASES = {
    "cane": "dog",
    "gatto": "cat",
    "cervo": "deer",
    "capriolo": "deer",
    "scoiattolo": "squirrel",
    "tamia": "chipmunk",
    "coniglio": "rabbit",
    "procione": "raccoon",
    "opossum": "opossum",
    "puzzola": "skunk",
    "moffetta": "skunk",
    "volpe": "fox",
    "marmotta": "groundhog",
    "woodchuck": "groundhog",
    "uccello": "bird",
    "altro": "other",
    "auto": "car",
    "automobile": "car",
    "macchina": "car",
    "camion": "truck",
    "furgone": "van",
    "moto": "motorcycle",
    "motocicletta": "motorcycle",
    "bici": "bicycle",
    "bicicletta": "bicycle",
    "autobus": "bus",
}


class InvalidDescriptionError(ValueError):
    """The model output is not valid JSON or does not match the schema."""


# Words that appear in Spanish or English sentences but never in Italian ones. Two of
# them in a summary mean the model answered in the wrong language (a local model once
# wrote "Una persona tiene un objeto en la entrada del garaje y se retira").
_FOREIGN_WORDS = frozenset(
    (
        "y", "el", "los", "las", "en", "es", "está", "están", "hacia", "desde", "pero", "muy",
        "también", "objeto", "garaje", "sobre", "junto", "puerta", "calle", "perro", "hombre",
        "mujer", "niño", "the", "and", "is", "are", "of", "with", "walks", "near", "door",
        "dog", "man", "woman", "outside", "inside", "person",
    )
)  # fmt: skip


def foreign_words(text: str) -> list[str]:
    """Spanish/English-only words found in ``text`` (empty for Italian text)."""
    return [w for w in re.findall(r"\w+", text.lower()) if w in _FOREIGN_WORDS]


class ClipDescription(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: str = Field(min_length=1, max_length=300, description="One Italian sentence.")
    # People in the area the camera watches: yard, deck, driveway, street, and the
    # garage interior for a garage camera (also people inside vehicles there).
    people_count: int = Field(ge=0, le=50)
    # People seen only inside the living space, through windows/glass doors or in a doorway.
    people_indoor_visible: int = Field(ge=0, le=50)
    vehicles: list[str]
    animals: list[str]
    package: bool
    activity: Activity
    unusual: bool
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("summary")
    @classmethod
    def _strip_summary(cls, value: str) -> str:
        value = value.strip()
        found = foreign_words(value)
        if len(found) >= 2:  # invalid output: retried, then the next describer
            raise ValueError(f"summary is not in Italian ({', '.join(found[:4])})")
        return value

    @field_validator("vehicles", "animals")
    @classmethod
    def _normalise_tags(cls, value: list[str]) -> list[str]:
        cleaned = [tag.strip().lower() for tag in value if tag.strip()]
        return list(dict.fromkeys(TAG_ALIASES.get(tag, tag) for tag in cleaned))

    @model_validator(mode="before")
    @classmethod
    def _activity_matches_subjects(cls, data: object) -> object:
        """Turn activity "none" into "other" when something is present in the watched area.

        Models (Qwen in Phase 0a, 6% of clips) sometimes report a dog on the deck with
        activity "none". The detections matter more than this label, so the label is
        corrected instead of rejecting the whole answer.
        """
        if not isinstance(data, dict) or data.get("activity") != "none":
            return data
        people = data.get("people_count")
        subjects = (
            (isinstance(people, int) and people > 0)
            or bool(data.get("vehicles"))
            or bool(data.get("animals"))
            or data.get("package") is True
        )
        if subjects:
            return {**data, "activity": "other"}
        return data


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
            f"{'.'.join(str(p) for p in err['loc']) or 'object'}: {err['msg']}"
            for err in exc.errors()
        )
        raise InvalidDescriptionError(f"schema mismatch: {errors}") from exc
