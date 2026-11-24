"""Prompt shared by all describers, so that backends are compared on equal terms."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from blink_describer.describers.schema import NO_ACTIVITY_SUMMARY
from blink_describer.media import Keyframe

SYSTEM_PROMPT = f"""\
You analyse short motion-triggered clips from a home security camera and return a JSON object.

Rules:
- Describe only what is clearly visible. Do not guess and do not invent details.
- Never identify, name or speculate about who a person is, and never describe ethnicity, \
age or other sensitive traits. Use neutral words such as "una persona", "un uomo", "una donna" \
only when obvious.
- Many clips are false positives (wind, rain, snow, insects, headlights, light changes, \
shadows, compression noise). In that case set "activity" to "none", "people_count" to 0, \
empty lists, "package" false, "unusual" false and "summary" to "{NO_ACTIVITY_SUMMARY}".

Fields:
- "summary": one sentence in Italian, at most 20 words, present tense, no preamble.
- "people_count": number of distinct people visible during the clip.
- "vehicles": moving or arriving/leaving vehicles, English lowercase singular nouns \
(car, truck, van, motorcycle, bicycle, bus, other). Ignore vehicles that stay parked.
- "animals": English lowercase singular nouns (dog, cat, deer, bird, squirrel, other).
- "package": true only if a parcel or package is carried, delivered, picked up or left.
- "activity": one of arriving, leaving, passing, loitering, delivery, other, none.
- "unusual": true only for behaviour a homeowner should check: trying doors or windows, \
looking into windows or cars, lingering at night, climbing fences, taking items.
- "confidence": 0.0 to 1.0, how sure you are of the summary.

Return only the JSON object, with exactly these keys and no Markdown:
{{"summary": "...", "people_count": 0, "vehicles": [], "animals": [], "package": false, \
"activity": "none", "unusual": false, "confidence": 0.0}}
"""


@dataclass(frozen=True)
class ClipContext:
    camera: str | None
    location: str | None
    recorded_at_local: datetime | None
    duration_s: float


def _part_of_day(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "afternoon"
    if 18 <= hour < 22:
        return "evening"
    return "night"


def context_text(context: ClipContext) -> str:
    camera = context.camera or "unknown camera"
    where = f" pointing at the {context.location}" if context.location else ""
    if context.recorded_at_local is not None:
        ts = context.recorded_at_local
        when = f"{ts:%A %Y-%m-%d %H:%M} local time ({_part_of_day(ts.hour)})"
    else:
        when = "unknown time"
    return f"Camera: {camera}{where}. Recorded: {when}. Clip duration: {context.duration_s:.0f} s."


def video_instruction(context: ClipContext) -> str:
    return f"{context_text(context)}\nDescribe the attached video clip."


def keyframes_intro(context: ClipContext, frames: Sequence[Keyframe]) -> str:
    return (
        f"{context_text(context)}\n"
        f"The following {len(frames)} images are frames sampled evenly from the clip, "
        "in chronological order. Describe the clip as a whole."
    )


def keyframe_label(index: int, total: int, frame: Keyframe) -> str:
    return f"Frame {index + 1}/{total} at t={frame.timestamp_s:.1f}s:"
