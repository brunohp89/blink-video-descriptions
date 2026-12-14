"""Prompt shared by all describers, so that backends are compared on equal terms."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from blink_describer.describers.schema import NO_ACTIVITY_SUMMARY
from blink_describer.media import Keyframe, MediaError, reference_jpeg

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = f"""\
You analyse short motion-triggered clips from a home security camera and return a JSON object.

Rules:
- Describe only what is clearly visible. Do not guess and do not invent details.
- Never identify, name or speculate about who a person is, and never describe ethnicity, \
age or other sensitive traits. Use neutral words such as "una persona", "un uomo", "una donna" \
only when obvious.
- Separate people in the WATCHED AREA from people seen inside the home's living space. The \
watched area is everything the camera covers directly: yard, deck, driveway, street, and the \
inside of the garage when the camera is in a garage. People inside a vehicle in the watched \
area are in the watched area. A person seen only through a window or glass door of the \
house, or standing in a doorway of the house without stepping into the watched area, is \
inside the living space, unless they step out or clearly reach out and touch or move \
something in the watched area: then they count in "people_count".
- Fixed parts of the scene (power outlets with a plug already in, cables, lamps, furniture, \
decorations) are not events. Never say that someone uses, plugs or touches them unless you \
clearly see a hand on them.
- Many clips are false positives (wind, rain, snow, insects, headlights, light changes, \
shadows, reflections, compression noise). If nothing relevant happens outside and nobody is \
visible inside, set "activity" to "none", both people counts to 0, empty lists, "package" \
false, "unusual" false and "summary" to "{NO_ACTIVITY_SUMMARY}".
- "Household notes", when given, describe the family's own pets. Use them only to name the \
species of an animal you can actually see; never report an animal because the notes say \
one lives here or often goes somewhere. They never identify people.
- When the camera view is described in Italian, reuse those Italian words for places \
(for example "terrazza", not a translation of an English word).

Fields:
- "summary": one sentence in ITALIAN (never Spanish, English or any other language), \
at most 20 words, present tense, no preamble. \
Mention people inside the house when visible.
- "people_count": number of distinct people in the watched area during the clip.
- "people_indoor_visible": number of distinct people seen only inside the living space.
- "vehicles": moving or arriving/leaving vehicles, English lowercase singular nouns \
(car, truck, van, motorcycle, bicycle, bus, other). Ignore vehicles that stay parked.
- "animals": every animal species visible in the watched area, English lowercase singular \
nouns from: dog, cat, deer, squirrel, chipmunk, rabbit, raccoon, opossum, skunk, fox, \
coyote, groundhog, bird, other. Look carefully for small or distant animals, also at night. \
Judge the species from size relative to the scene (steps, chairs, fence boards), shape, tail \
and movement: a small animal with a bushy tail moving in quick hops is a squirrel, not a dog. \
If an animal is small, far, dark or partly hidden and the species is not clear, use "other" \
and call it "un piccolo animale" in the summary instead of guessing. \
Do not list pets seen only inside the house, through glass or with just the head out of a \
doorway (mention them in the summary if useful).
- "package": true only if a parcel or package is carried, delivered, picked up or left.
- "activity": one of arriving, leaving, passing, loitering, delivery, other, none. It must \
not be "none" when "people_count" > 0, "vehicles" or "animals" are not empty, or "package" \
is true. Use "other" when something happens outside that fits no other value, for example \
a pet moving on the deck.
- "unusual": true only for behaviour that suggests an intruder or a threat: a stranger trying \
doors or windows from outside, looking into windows or cars, lingering at night, climbing \
fences, taking items, or covering or moving the camera. Ordinary chores (moving bins, \
carrying things, letting a pet out) and people of the house at a door are not unusual.
- "confidence": 0.0 to 1.0, how sure you are of the summary.

Return only the JSON object, with exactly these keys and no Markdown:
{{"summary": "...", "people_count": 0, "people_indoor_visible": 0, "vehicles": [], \
"animals": [], "package": false, "activity": "none", "unusual": false, "confidence": 0.0}}
"""


@dataclass(frozen=True)
class ClipContext:
    camera: str | None
    location: str | None
    recorded_at_local: datetime | None
    duration_s: float
    # Free text about the household's own pets (from config ``household``).
    household: str | None = None
    # How to tell apart the species seen around the house (config ``animal_guide``).
    animal_guide: str | None = None
    # Photos of the household's own animals (config ``reference_photos``), JPEG bytes.
    reference_photos: tuple[bytes, ...] = ()
    reference_description: str | None = None
    reference_name: str | None = None


@dataclass(frozen=True)
class References:
    """The household's reference photos as loaded from ``reference_photos``."""

    photos: tuple[bytes, ...] = ()
    description: str | None = None
    name: str | None = None


NO_REFERENCES = References()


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
    view = f" View: {context.location}." if context.location else ""
    if context.recorded_at_local is not None:
        ts = context.recorded_at_local
        when = f"{ts:%A %Y-%m-%d %H:%M} local time ({_part_of_day(ts.hour)})"
    else:
        when = "unknown time (judge day or night only from the image)"
    text = f"Camera: {camera}.{view} Recorded: {when}. Clip duration: {context.duration_s:.0f} s."
    if context.household:
        text += f"\nHousehold notes: {context.household}"
    if context.animal_guide:
        text += (
            "\nAnimal identification guide (only to tell apart species you actually see; "
            f"it does not mean any of them is in this clip):\n{context.animal_guide.strip()}"
        )
    return text


def video_instruction(context: ClipContext) -> str:
    return f"{context_text(context)}\nDescribe the attached video clip."


def keyframes_intro(context: ClipContext, frames: Sequence[Keyframe]) -> str:
    return (
        f"{context_text(context)}\n"
        f"The following {len(frames)} images are frames sampled evenly from the clip, "
        "in chronological order. Describe the clip as a whole."
    )


def reference_intro(context: ClipContext) -> str:
    who = context.reference_description or "our own dog"
    text = (
        f"Reference photos of {who}, taken by these cameras (by day and in infrared at "
        "night). They are NOT part of the clip. Use them only to recognise this animal if "
        "you actually see an animal in the clip: one that matches them is this animal "
        "(for a dog, report dog, not cat). Never report it unless it is clearly visible "
        "in the clip itself."
    )
    name = context.reference_name
    if name:
        text += (
            f" Its name is {name}: when you recognise it, call it {name} in the summary "
            f'(e.g. "{name} attraversa il prato") and still list its species in animals. '
            f"Call any animal that does not clearly match the photos by its species "
            f'("un cane", "un gatto"), never {name}.'
        )
    return text


def reference_label(index: int, total: int) -> str:
    return f"Reference photo {index + 1}/{total} (not from the clip):"


def reference_photos_for(config: object) -> References:
    """The configured photos, description and name, loaded once (empty when none)."""
    ref = getattr(config, "reference_photos", None)
    if ref is None:
        return References()
    photos = load_reference_photos(ref.files, ref.max_width)
    logger.info("reference photos: %d of %d loaded", len(photos), len(ref.files))
    return References(photos, ref.description, ref.name)


def load_reference_photos(files: Sequence[Path], max_width: int) -> tuple[bytes, ...]:
    """The photos as small JPEGs; missing or unreadable files are skipped with a warning."""
    photos: list[bytes] = []
    for path in files:
        try:
            photos.append(reference_jpeg(path, max_width))
        except (MediaError, OSError) as exc:
            logger.warning("reference photo %s skipped: %s", path, exc)
    return tuple(photos)


def keyframe_label(index: int, total: int, frame: Keyframe) -> str:
    return f"Frame {index + 1}/{total} at t={frame.timestamp_s:.1f}s:"
