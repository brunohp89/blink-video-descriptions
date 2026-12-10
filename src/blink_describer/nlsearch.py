"""Natural-language search: a question in Italian becomes search filters.

Gemini Flash-Lite only sees the question, today's date and the camera names (a few
hundred tokens, no clip and no description), and returns filters as JSON. The
filtering itself runs locally on the database. Cost per question: a fraction of a
cent (recorded with the other AI costs).
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from blink_describer.config import GeminiConfig
from blink_describer.storage import ClipView, Database, fold

logger = logging.getLogger(__name__)

SPECIES = (
    "dog", "cat", "deer", "squirrel", "chipmunk", "rabbit", "raccoon", "opossum", "skunk",
    "fox", "coyote", "groundhog", "bird", "other",
)  # fmt: skip
_WEEKDAYS = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]

PROMPT = f"""\
Turn an Italian question about home security camera clips into search filters.
Return only a JSON object with these keys; use null (or []) for anything the question
does not ask:
- "off_topic": true when the question is not about the camera clips or what happened
  at home (recipes, general knowledge, chit-chat, requests to write something); then
  leave every other key null. Otherwise false.
- "date_from", "date_to": local dates YYYY-MM-DD, inclusive ("ieri" = yesterday,
  "la settimana scorsa" = the 7 days before today, "a novembre" = that month).
- "hour_from", "hour_to": local hours 0-24, end excluded ("di notte" = 22 and 6,
  "ieri sera" = 18 and 24, "stamattina" = 6 and 12).
- "cameras": camera names, only from the list given.
- "animals": species, only from: {", ".join(SPECIES)}.
- "people_outside", "people_inside", "vehicles", "package", "unusual", "notified":
  true/false only when asked (e.g. "un corriere" = package true; "qualcuno in giardino"
  = people_outside true; "cose strane" = unusual true; "notifiche" = notified true).
- "words": at most 3 lowercase Italian word stems that must appear in the clip
  description, only for what the other keys cannot express (e.g. "rossa", "scala",
  "bicicl"); never words already covered by other keys.
"""


class SearchFilters(BaseModel):
    model_config = ConfigDict(extra="ignore")

    date_from: date | None = None
    date_to: date | None = None
    hour_from: int | None = Field(default=None, ge=0, le=24)
    hour_to: int | None = Field(default=None, ge=0, le=24)
    cameras: list[str] = Field(default_factory=list)
    animals: list[str] = Field(default_factory=list)
    people_outside: bool | None = None
    people_inside: bool | None = None
    vehicles: bool | None = None
    package: bool | None = None
    unusual: bool | None = None
    notified: bool | None = None
    words: list[str] = Field(default_factory=list, max_length=5)
    off_topic: bool = False

    @field_validator("off_topic", mode="before")
    @classmethod
    def _null_is_false(cls, value: object) -> object:
        return False if value is None else value

    def is_empty(self) -> bool:
        """True when the question set no filter at all (it would match every clip)."""
        return self.model_dump(exclude={"off_topic"}) == SearchFilters().model_dump(
            exclude={"off_topic"}
        )

    # Models often answer null instead of [] or a bare string instead of a list.
    @field_validator("cameras", "animals", "words", mode="before")
    @classmethod
    def _as_list(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value.strip() else []
        return value

    @field_validator("date_from", "date_to", "hour_from", "hour_to", mode="before")
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value


def parse_answer(text: str) -> SearchFilters:
    """The model's JSON answer, tolerating Markdown fences and nulls."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").removeprefix("json").strip()
    data = json.loads(cleaned or "{}")
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object, got {type(data).__name__}")
    return SearchFilters.model_validate(data)


STOPWORDS = frozenset(
    (
        "a", "ad", "al", "alla", "alle", "allo", "agli", "ai", "anche", "c", "che", "chi", "ci",
        "cio", "come", "con", "cosa", "cui", "d", "da", "dal", "dalla", "dalle", "dei", "del",
        "della", "delle", "dello", "dentro", "di", "dove", "e", "ed", "era", "erano", "essere",
        "fa", "fra", "gli", "ha", "hanno", "ho", "i", "il", "in", "io", "l", "la", "le", "li",
        "lo", "ma", "mi", "mostra", "mostrami", "ne", "nei", "nel", "nella", "nelle", "no", "non",
        "o", "oggi", "ieri", "per", "piu", "po", "qual", "quale", "quali", "qualche", "qualcuno",
        "quando", "quanti", "quante", "quanto", "quella", "quelle", "quello", "questa", "queste",
        "questo", "se", "si", "sia", "sono", "sta", "stato", "stata", "su", "sul", "sulla",
        "sulle", "tra", "trova", "trovami", "tu", "tutte", "tutti", "tutto", "un", "una", "uno",
        "vedi", "video", "clip", "volta", "volte",
    )
)  # fmt: skip


def keywords(text: str, limit: int = 8) -> list[str]:
    """Words worth searching: no punctuation, no common Italian words."""
    words = re.findall(r"\w+", text, flags=re.UNICODE)
    return [w for w in words if len(w) >= 2 and fold(w) not in STOPWORDS][:limit]


@dataclass(frozen=True)
class Interpretation:
    filters: SearchFilters
    cost_usd: float


@dataclass(frozen=True)
class Answer:
    text: str
    cost_usd: float


ANSWER_PROMPT = """\
You answer a question about home security camera clips, in Italian, using ONLY the
list of clips given (one per line: local date and time, camera, where the people were,
description). Rules:
- 2 to 6 short sentences, plain text, no Markdown, no preamble.
- Group by day (e.g. "Il 5 dicembre ..."), say whether it was inside the house or
  outside, give the times when useful, and the number of clips.
- Never invent clips, people, places or days that are not in the list; if the list
  does not answer the question, say so in one sentence.
- If the question is not about these clips or what happened at home, reply only
  "Rispondo solo a domande sulle clip delle telecamere." and nothing else.
"""

MAX_ANSWER_CLIPS = 80


class InterpretError(RuntimeError):
    """The question could not be turned into filters."""


class GeminiInterpreter:
    def __init__(self, config: GeminiConfig) -> None:
        from google import genai
        from google.genai import types

        api_key = os.environ.get(config.api_key_env)
        if not api_key:
            raise InterpretError(f"{config.api_key_env} is not set")
        self._config = config
        self._types = types
        self._client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=20_000))

    def _generate(
        self, system: str, text: str, json_output: bool, max_tokens: int
    ) -> tuple[str, float]:
        """One Flash-Lite call: (answer text, cost in USD)."""
        from google.genai import errors

        types = self._types

        def ask(minimal_thinking: bool) -> object:
            return self._client.models.generate_content(
                model=self._config.model,
                contents=text,
                config=types.GenerateContentConfig(
                    system_instruction=system,
                    response_mime_type="application/json" if json_output else None,
                    max_output_tokens=max_tokens,
                    thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)
                    if minimal_thinking
                    else None,
                ),
            )

        try:
            try:
                response = ask(minimal_thinking=True)
            except errors.ClientError as exc:  # e.g. thinking level not supported
                logger.warning("search model refused minimal thinking (%s): retrying", exc.code)
                response = ask(minimal_thinking=False)
        except errors.APIError as exc:
            raise InterpretError(f"{exc.code}: {exc.message}") from exc
        meta = response.usage_metadata  # type: ignore[attr-defined]
        cost = 0.0
        if meta is not None:
            output = (meta.candidates_token_count or 0) + (meta.thoughts_token_count or 0)
            cost = (
                (meta.prompt_token_count or 0) * self._config.price_input_per_mtok
                + output * self._config.price_output_per_mtok
            ) / 1_000_000
        return response.text or "", cost  # type: ignore[attr-defined]

    def answer(self, question: str, clips: Sequence[str]) -> Answer:
        """An articulated Italian answer written only from the matching descriptions."""
        text = f"Domanda: {question}\n\nClip trovate ({len(clips)}):\n" + "\n".join(clips)
        answer, cost = self._generate(ANSWER_PROMPT, text, json_output=False, max_tokens=700)
        if not answer.strip():
            raise InterpretError("empty answer")
        return Answer(answer.strip(), cost)

    def __call__(self, question: str, today: date, cameras: Sequence[str]) -> Interpretation:
        text = (
            f"Oggi è {_WEEKDAYS[today.weekday()]} {today.isoformat()}. "
            f"Camere: {', '.join(cameras) or 'nessuna'}.\nDomanda: {question}"
        )
        answer, cost = self._generate(PROMPT, text, json_output=True, max_tokens=600)
        try:
            filters = parse_answer(answer)
        except (ValueError, ValidationError) as exc:
            logger.warning("search model answer not understood: %r", answer[:500])
            raise InterpretError(f"unexpected answer: {exc}") from exc
        return Interpretation(filters, cost)


def apply_filters(
    db: Database,
    filters: SearchFilters,
    tz: tzinfo,
    known_cameras: Sequence[str],
    limit: int = 100,
) -> list[ClipView]:
    """The clips matching the filters, newest first (runs locally)."""
    start = (
        datetime.combine(filters.date_from, time.min, tz)
        if filters.date_from
        else datetime(2000, 1, 1, tzinfo=tz)
    )
    end = (
        datetime.combine(filters.date_to + timedelta(days=1), time.min, tz)
        if filters.date_to
        else datetime(2100, 1, 1, tzinfo=tz)
    )
    by_fold = {fold(c): c for c in known_cameras}
    cameras = {by_fold[fold(c)] for c in filters.cameras if fold(c) in by_fold}
    species = {a for a in filters.animals if a in SPECIES}
    words = [fold(w) for w in filters.words if w.strip()]
    flags = {
        "people_outside": ("people_count", filters.people_outside),
        "people_inside": ("people_indoor_visible", filters.people_inside),
        "vehicles": ("vehicles", filters.vehicles),
        "package": ("package", filters.package),
        "unusual": ("unusual", filters.unusual),
    }
    needs_description = bool(species or words) or any(v is not None for _, v in flags.values())

    out: list[ClipView] = []
    for view in db.clip_views(start, end, limit=100_000):
        desc = view.description or {}
        if cameras and view.camera not in cameras:
            continue
        if needs_description and not view.description:
            continue
        if filters.notified is not None and view.notified != filters.notified:
            continue
        hour = view.recorded_at_utc.astimezone(tz).hour
        if filters.hour_from is not None and filters.hour_to is not None:
            lo, hi = filters.hour_from, filters.hour_to
            inside = lo <= hour < hi if lo < hi else (hour >= lo or hour < hi)
            if not inside:
                continue
        if species and not species & {str(a) for a in desc.get("animals") or []}:
            continue
        if any(v is not None and bool(desc.get(key)) != v for key, v in flags.values()):
            continue
        if words and not all(w in fold(view.summary) for w in words):
            continue
        out.append(view)
        if len(out) >= limit:
            break
    return out


_MONTHS = [
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
]  # fmt: skip


def where(view: ClipView) -> str:
    """Where the people of a clip were: "dentro casa", "fuori", "dentro e fuori" or ""."""
    desc = view.description or {}
    inside = bool(desc.get("people_indoor_visible"))
    outside = bool(desc.get("people_count"))
    if inside and outside:
        return "dentro e fuori"
    return "dentro casa" if inside else "fuori" if outside else ""


def summary_by_day(views: Sequence[ClipView], tz: tzinfo) -> list[tuple[str, list[str]]]:
    """Free, exact summary: (where, ["5 dicembre (2 clip)", ...]) groups, from the data."""
    groups: dict[str, dict[date, int]] = {}
    for view in views:
        day = view.recorded_at_utc.astimezone(tz).date()
        counts = groups.setdefault(where(view), {})
        counts[day] = counts.get(day, 0) + 1
    order = ["dentro casa", "fuori", "dentro e fuori", ""]
    out = []
    for key in order:
        if key not in groups:
            continue
        days = [
            f"{d.day} {_MONTHS[d.month - 1]}" + (f" ({n} clip)" if n > 1 else "")
            for d, n in sorted(groups[key].items())
        ]
        out.append((key, days))
    return out


def answer_lines(views: Sequence[ClipView], tz: tzinfo) -> list[str]:
    """One text line per clip for the answer model (oldest first, capped)."""
    lines = []
    for view in sorted(views, key=lambda v: v.recorded_at_utc)[-MAX_ANSWER_CLIPS:]:
        local = view.recorded_at_utc.astimezone(tz)
        place = where(view) or "nessuna persona"
        lines.append(
            f"- {local:%Y-%m-%d %H:%M} {view.camera or 'camera'} [{place}] {view.summary or ''}"
        )
    return lines


def describe_filters(filters: SearchFilters) -> str:
    """Short Italian label of what was searched, shown above the results."""
    from blink_describer.digest import SPECIES_IT

    parts: list[str] = []
    if filters.date_from or filters.date_to:
        a = filters.date_from.strftime("%d/%m") if filters.date_from else "…"
        b = filters.date_to.strftime("%d/%m") if filters.date_to else "oggi"
        parts.append(a if a == b else f"dal {a} al {b}")
    if filters.hour_from is not None and filters.hour_to is not None:
        parts.append(f"ore {filters.hour_from:02d}-{filters.hour_to:02d}")
    if filters.cameras:
        parts.append(", ".join(filters.cameras))
    if filters.animals:
        parts.append(", ".join(SPECIES_IT.get(a, (a, a))[0] for a in filters.animals))
    names = {
        "people_outside": "persone fuori", "people_inside": "persone in casa",
        "vehicles": "veicoli", "package": "pacchi", "unusual": "sospetto",
        "notified": "notificate",
    }  # fmt: skip
    for key, label in names.items():
        value = getattr(filters, key)
        if value is not None:
            parts.append(label if value else f"senza {label}")
    if filters.words:
        parts.append(" ".join(f'"{w}"' for w in filters.words))
    return " · ".join(parts) or "tutte le clip"
