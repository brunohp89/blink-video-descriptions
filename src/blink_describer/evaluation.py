"""Hand-written labels for Phase 0a clips and per-backend detection metrics.

``labels.csv`` columns (one row per clip; empty cells mean 0 / no):

- ``clip``: path relative to the ``--clips`` folder, with ``/`` separators
- ``people_outside``: people in the area the camera watches (garage interior included)
- ``people_inside``: people seen only inside the living space, through glass or in a doorway
- ``animals``, ``vehicles``: tags separated by ``;`` (e.g. ``dog;cat``); empty, 0 or no if none
- ``package``, ``unusual``: 1/0, yes/no, si/no, vero/falso, x

Comma- and semicolon-separated files are both accepted (Excel with Italian regional
settings saves with ``;``).
- ``notes``: free text, ignored
"""

from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

LABEL_FIELDS = [
    "clip",
    "people_outside",
    "people_inside",
    "animals",
    "vehicles",
    "package",
    "unusual",
    "notes",
]
CHECKS = ["person_outside", "person_inside", "animal", "vehicle", "package", "notify"]

# Includes Excel's Italian booleans (VERO/FALSO).
_TRUE = {"1", "y", "yes", "s", "si", "sì", "true", "vero", "x"}
_FALSE = {"", "0", "n", "no", "false", "falso"}


class LabelError(ValueError):
    """The labels file is malformed."""


@dataclass(frozen=True)
class ClipLabel:
    clip: str
    people_outside: int
    people_inside: int
    animals: frozenset[str]
    vehicles: frozenset[str]
    package: bool
    unusual: bool


@dataclass(frozen=True)
class Observation:
    """Presence flags for one clip, from labels or from a model."""

    person_outside: bool
    person_inside: bool
    animal: bool
    vehicle: bool
    package: bool
    notify: bool

    def get(self, check: str) -> bool:
        return bool(getattr(self, check))


@dataclass
class Confusion:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    def add(self, expected: bool, predicted: bool) -> None:
        if expected and predicted:
            self.tp += 1
        elif predicted:
            self.fp += 1
        elif expected:
            self.fn += 1
        else:
            self.tn += 1

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None


@dataclass
class BackendScore:
    checks: dict[str, Confusion] = field(
        default_factory=lambda: {check: Confusion() for check in CHECKS}
    )
    failed: int = 0


def _parse_bool(value: str, where: str) -> bool:
    text = value.strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise LabelError(f"{where}: expected yes/no, got {value!r}")


def _parse_count(value: str, where: str) -> int:
    text = value.strip().lower()
    if text in _FALSE:
        return 0
    if text in _TRUE - {"1"}:
        return 1
    try:
        count = int(text)
    except ValueError as exc:
        raise LabelError(f"{where}: expected a number, got {value!r}") from exc
    if count < 0:
        raise LabelError(f"{where}: negative count")
    return count


# Cells meaning "none" in a tag column (people often write 0 or no instead of leaving
# the cell empty).
_NO_TAGS = _FALSE | {"none", "nessuno", "nessuna", "-", "n/a", "[]"}


def _parse_tags(value: str) -> frozenset[str]:
    parts = value.replace(",", ";").split(";")
    tags = {p.strip().lower() for p in parts}
    return frozenset(tag for tag in tags if tag not in _NO_TAGS)


def normalise_clip_key(clip: str) -> str:
    return PurePosixPath(clip.strip().replace("\\", "/")).as_posix()


def write_label_template(path: Path, clips: Sequence[str]) -> None:
    """Write an empty labels file for ``clips``. Refuses to overwrite an existing file."""
    if path.exists():
        raise LabelError(f"{path} already exists, not overwriting")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=LABEL_FIELDS)
        writer.writeheader()
        for clip in clips:
            writer.writerow({"clip": normalise_clip_key(clip)})


def load_labels(path: Path) -> dict[str, ClipLabel]:
    try:
        handle = path.open(newline="", encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise LabelError(f"labels file not found: {path}") from exc
    labels: dict[str, ClipLabel] = {}
    with handle:
        header = handle.readline()
        handle.seek(0)
        if header.startswith("\ufeff"):  # BOM left by a second save in another editor
            handle.read(1)
        # Excel with Italian regional settings saves CSV with ";" as separator.
        delimiter = ";" if header.count(";") > header.count(",") else ","
        reader = csv.DictReader(handle, delimiter=delimiter)
        missing = set(LABEL_FIELDS) - {"notes"} - set(reader.fieldnames or [])
        if missing:
            raise LabelError(f"{path}: missing columns {sorted(missing)}")
        for line, row in enumerate(reader, start=2):
            clip = normalise_clip_key(row.get("clip") or "")
            if not clip:
                continue
            where = f"{path.name}:{line}"
            labels[clip] = ClipLabel(
                clip=clip,
                people_outside=_parse_count(row.get("people_outside") or "", where),
                people_inside=_parse_count(row.get("people_inside") or "", where),
                animals=_parse_tags(row.get("animals") or ""),
                vehicles=_parse_tags(row.get("vehicles") or ""),
                package=_parse_bool(row.get("package") or "", where),
                unusual=_parse_bool(row.get("unusual") or "", where),
            )
    return labels


def find_label(labels: Mapping[str, ClipLabel], clip: str) -> ClipLabel | None:
    """Match by relative path, then by file name when that is unique."""
    key = normalise_clip_key(clip)
    if key in labels:
        return labels[key]
    name = PurePosixPath(key).name
    matches = [label for k, label in labels.items() if PurePosixPath(k).name == name]
    return matches[0] if len(matches) == 1 else None


def score(
    rows: Iterable[tuple[str, Observation, Observation | None]],
) -> dict[str, BackendScore]:
    """Aggregate (backend, expected, predicted) triples; predicted None = failed call."""
    scores: dict[str, BackendScore] = defaultdict(BackendScore)
    for backend, expected, predicted in rows:
        if predicted is None:
            scores[backend].failed += 1
            continue
        for check in CHECKS:
            scores[backend].checks[check].add(expected.get(check), predicted.get(check))
    return dict(scores)


def write_metrics_csv(path: Path, scores: Mapping[str, BackendScore]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(["backend", "check", "tp", "fp", "fn", "tn", "precision", "recall"])
        for backend, result in scores.items():
            for check, c in result.checks.items():
                writer.writerow(
                    [
                        backend,
                        check,
                        c.tp,
                        c.fp,
                        c.fn,
                        c.tn,
                        "" if c.precision is None else f"{c.precision:.3f}",
                        "" if c.recall is None else f"{c.recall:.3f}",
                    ]
                )


def _fmt_ratio(value: float | None) -> str:
    return "  -" if value is None else f"{value:.2f}"


def format_metrics(scores: Mapping[str, BackendScore], labelled_clips: int) -> str:
    """Plain-text table of precision/recall per backend and check."""
    width = max([30, *(len(name) for name in scores)])
    header = f"{'backend':<{width}} {'failed':>6} " + " ".join(f"{c:>15}" for c in CHECKS)
    lines = [
        f"Accuracy vs labels ({labelled_clips} labelled clips), precision/recall per check:",
        header,
        "-" * len(header),
    ]
    for backend, result in scores.items():
        pairs = [
            f"{_fmt_ratio(result.checks[c].precision)}/{_fmt_ratio(result.checks[c].recall)}"
            for c in CHECKS
        ]
        cells = " ".join(f"{pair:>15}" for pair in pairs)
        lines.append(f"{backend:<{width}} {result.failed:>6} {cells}")
    lines.append(
        "precision = of the clips the model flagged, share that were right; "
        "recall = of the real cases, share the model caught. '-' = no cases."
    )
    return "\n".join(lines)
