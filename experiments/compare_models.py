"""Compare describers on the clips the family rated in the app (👍/👎).

Every rating stores what is really in the clip (people outside and inside, animals,
vehicles, package, unusual): those facts are the labels. This script reads the rated
clips straight from the Pi's database and archive, with their real camera and time, runs
the chosen backends on each one and scores them like Phase 0a (precision/recall per
check, notify decision under the configured policy), plus species accuracy and cost.

It writes, next to each other:

- ``<out>.csv``: one row per clip x backend, in the Phase 0a format (``rescore.py``
  can re-score it or simulate chains later without calling any model);
- ``<out>_labels.csv``: the labels taken from the ratings;
- ``<out>_metrics.csv``: precision/recall per backend and check.

Rows are flushed as they are written; running again with the same ``--out`` skips the
clip x backend pairs already done, so an interrupted run resumes where it stopped.

Run it on the Pi from the project folder, as root (it reads the archive and .env)::

    sudo .venv/bin/python -m experiments.compare_models --list
    sudo .venv/bin/python -m experiments.compare_models \\
        --backends gemini_hydrogen_video,gemini_neon_video,claude_haiku_frames --out results/round6
"""

from __future__ import annotations

import argparse
import csv
import logging
import re
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from blink_describer.config import (
    AnthropicConfig,
    AppConfig,
    ConfigError,
    GeminiConfig,
    OpenAICompatibleConfig,
    load_config,
)
from blink_describer.describers.base import DescribeRequest, DescribeResult
from blink_describer.describers.prompt import (
    NO_REFERENCES,
    ClipContext,
    References,
    reference_photos_for,
)
from blink_describer.digest import SPECIES_IT
from blink_describer.evaluation import (
    LABEL_FIELDS,
    ClipLabel,
    Observation,
    format_metrics,
    score,
    write_metrics_csv,
)
from blink_describer.media import MediaError, extract_keyframes, probe
from blink_describer.storage import Database, FeedbackRecord, fold
from experiments.phase0a_describe import (
    CSV_FIELDS,
    PreparedClip,
    _build_describers,
    _expected,
    _observed,
    _print_summary,
    _row,
)

logger = logging.getLogger("compare")

# Rough tokens per clip for the cost estimate before the run (Phase 0a averages: native
# video ~1.6k input tokens; keyframes cost ~500 tokens per frame at 768 px plus the
# prompt; output includes thinking).
_EST_PROMPT_TOKENS = 1500
_EST_VIDEO_TOKENS = 1600
_EST_TOKENS_PER_FRAME = 500
_EST_OUTPUT_TOKENS = 900


@dataclass(frozen=True)
class RatedClip:
    rel_path: str  # relative to the archive folder: the key in every CSV
    path: Path
    label: ClipLabel
    record: FeedbackRecord
    conflict: bool  # raters disagreed on the facts: the latest rating is used


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--backends", help="comma-separated describers (default: phase0a.backends)")
    parser.add_argument(
        "--out", type=Path, help="output path without extension (default: results/compare_<n>)"
    )
    parser.add_argument("--only", choices=["all", "wrong", "correct"], default="all",
                        help="rated clips to use: all, only 👎, only 👍")  # fmt: skip
    parser.add_argument("--limit", type=int, help="use at most N clips (newest first)")
    parser.add_argument(
        "--list",
        action="store_true",
        help="show the rated clips, the backends and the estimated cost, then exit",
    )
    parser.add_argument("--yes", action="store_true", help="do not ask before spending")
    parser.add_argument(
        "--check-notes",
        action="store_true",
        help="only list ratings whose comment contradicts the rated fields, then exit",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be >= 1")
    return args


def _label(rel_path: str, record: FeedbackRecord) -> ClipLabel:
    facts = record.facts
    return ClipLabel(
        clip=rel_path,
        people_outside=facts.people_outside,
        people_inside=facts.people_inside,
        animals=frozenset(a.lower() for a in facts.animals),
        vehicles=frozenset({"vehicle"}) if facts.vehicles else frozenset(),
        package=facts.package,
        unusual=facts.unusual,
    )


def rated_clips(
    records: Sequence[FeedbackRecord], archive_dir: Path, only: str = "all"
) -> list[RatedClip]:
    """One labelled clip per rated clip: the latest rating wins, disagreements are flagged.

    Clips whose file is no longer in the archive are skipped.
    """
    by_clip: dict[int, list[FeedbackRecord]] = defaultdict(list)
    for record in records:
        by_clip[record.clip_id].append(record)
    out: list[RatedClip] = []
    root = archive_dir.resolve()
    for group in by_clip.values():
        latest = max(group, key=lambda r: r.created_at)
        if (only == "wrong" and latest.correct) or (only == "correct" and not latest.correct):
            continue
        path = latest.archive_path
        if path is None or not path.is_file():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            continue
        rel = resolved.relative_to(root).as_posix()
        conflict = len({r.facts for r in group}) > 1
        out.append(RatedClip(rel, resolved, _label(rel, latest), latest, conflict))
    out.sort(key=lambda c: c.record.recorded_at_utc or c.record.created_at, reverse=True)
    return out


def _prepare(
    clip: RatedClip,
    config: AppConfig,
    need_keyframes: bool,
    references: References = NO_REFERENCES,
) -> PreparedClip:
    info = probe(clip.path)
    when = clip.record.recorded_at_utc
    context = ClipContext(
        camera=clip.record.camera,
        location=config.camera_location(clip.record.camera),
        recorded_at_local=when.astimezone(config.tz) if when is not None else None,
        duration_s=info.duration_s,
        household=config.household,
        animal_guide=config.animal_guide,
        reference_photos=references.photos,
        reference_description=references.description,
        reference_name=references.name,
    )
    media = config.media
    keyframes = (
        extract_keyframes(
            clip.path,
            info.duration_s,
            media.keyframes,
            media.keyframe_max_width,
            media.keyframe_jpeg_quality,
        )
        if need_keyframes
        else ()
    )
    return PreparedClip(
        clip.path, clip.rel_path, context, info.size_bytes, info.has_audio, keyframes
    )


# --- consistency of the comments with the rated facts ------------------------------

_NEGATIONS = {"non", "no", "nessun", "nessuno", "nessuna", "niente", "nulla", "senza", "neanche"}
_EXTRA_SPECIES = {
    "bassotto": "dog", "cagnolino": "dog", "cagnolina": "dog", "cucciolo": "dog",
    "gattino": "cat", "micio": "cat", "moffetta": "skunk", "capriolo": "deer",
    "daino": "deer", "uccellino": "bird", "piccione": "bird", "corvo": "bird",
}  # fmt: skip
_PEOPLE = {
    "persona", "persone", "uomo", "donna", "bambino", "bambina", "bambini", "ragazzo",
    "ragazza", "ragazzi", "postino", "corriere", "fattorino", "qualcuno", "gente", "signore",
    "signora", "ladro", "intruso", "giardiniere", "operaio",
}  # fmt: skip
_VEHICLES = {
    "auto", "macchina", "furgone", "furgoncino", "camion", "moto", "motorino", "scooter",
    "bici", "bicicletta", "veicolo", "pickup", "suv", "van", "trattore", "tosaerba",
}  # fmt: skip
_PACKAGE = {"pacco", "pacchi", "pacchetto", "scatola", "busta", "consegna", "consegnato"}
_ANIMAL_GENERIC = {"animale", "animali", "bestia"}
_NOTHING = re.compile(r"\bnon c ?era (niente|nulla|nessuno)\b|\bvuot[ao]\b|\bnessuna attivita\b")


def _species_word(word: str) -> str | None:
    if word in _EXTRA_SPECIES:
        return _EXTRA_SPECIES[word]
    for species, names in SPECIES_IT.items():
        if species != "other" and (word == species or word in {fold(n) for n in names}):
            return species
    return None


def note_issues(
    record: FeedbackRecord, people_names: Sequence[str] = (), pet_name: str | None = None
) -> list[str]:
    """Where the comment says something the rated fields do not (Italian, best effort).

    A word right after a negation ("non un gatto", "nessuna persona") does not count.
    """
    note = record.note or ""
    if not note.strip():
        return []
    words = re.findall(r"\w+", fold(note.replace("'", " ")))
    facts = record.facts
    names = {fold(n) for n in people_names}

    def mentioned(match: set[str]) -> bool:
        return any(
            w in match and not _NEGATIONS & set(words[max(0, i - 4) : i])
            for i, w in enumerate(words)
        )

    issues: list[str] = []
    for i, word in enumerate(words):
        species = _species_word(word)
        if species is None or _NEGATIONS & set(words[max(0, i - 4) : i]):
            continue
        if species not in {a.lower() for a in facts.animals}:
            issues.append(f"il commento cita «{word}» ma tra gli animali non c'è {species}")
    if not facts.animals and mentioned(_ANIMAL_GENERIC):
        issues.append("il commento parla di un animale ma il campo animali è vuoto")
    if pet_name and not facts.animals and mentioned({fold(pet_name)}):
        issues.append(f"il commento cita {pet_name} ma il campo animali è vuoto")
    if not facts.people_outside and not facts.people_inside and mentioned(_PEOPLE | names):
        issues.append("il commento cita una persona ma persone fuori e dentro sono 0")
    if not facts.vehicles and mentioned(_VEHICLES):
        issues.append("il commento cita un veicolo ma il campo veicoli è vuoto")
    if not facts.package and mentioned(_PACKAGE):
        issues.append("il commento cita un pacco o una consegna ma il campo pacco è no")
    anything = (
        facts.people_outside or facts.people_inside or facts.animals or facts.vehicles
        or facts.package
    )  # fmt: skip
    if anything and _NOTHING.search(" ".join(words)):
        issues.append("il commento dice che non c'era nulla ma i campi segnano qualcosa")
    return list(dict.fromkeys(issues))


def estimate_cost(config: AppConfig, backend: str, clips: int) -> float | None:
    """Rough dollars for ``clips`` clips on one backend; None for free local models."""
    cfg = config.describers[backend]
    if isinstance(cfg, OpenAICompatibleConfig):
        return None
    if isinstance(cfg, GeminiConfig) and cfg.input == "video":
        tokens_in = _EST_PROMPT_TOKENS + _EST_VIDEO_TOKENS
    else:
        tokens_in = _EST_PROMPT_TOKENS + _EST_TOKENS_PER_FRAME * config.media.keyframes
    if cfg.use_reference_photos and config.reference_photos is not None:
        tokens_in += _EST_TOKENS_PER_FRAME * len(config.reference_photos.files)
    per_clip = (
        tokens_in * cfg.price_input_per_mtok + _EST_OUTPUT_TOKENS * cfg.price_output_per_mtok
    ) / 1_000_000
    return per_clip * clips


def species_report(
    rows: Sequence[tuple[str, ClipLabel, DescribeResult]],
) -> list[str]:
    """Per backend, on clips with a labelled animal: species exactly right, and missed."""
    stats: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # labelled, exact, none seen
    for backend, label, result in rows:
        if not label.animals or result.description is None:
            continue
        seen = frozenset(a.lower() for a in result.description.animals)
        stats[backend][0] += 1
        stats[backend][1] += seen == label.animals
        stats[backend][2] += not seen
    lines = ["Species on clips with a labelled animal (exact = same species, nothing more):"]
    for backend, (n, exact, missed) in stats.items():
        lines.append(f"  {backend:<30} {n:>3} clips · exact {exact}/{n} · no animal seen {missed}")
    return lines if stats else []


def name_report(
    rows: Sequence[tuple[str, ClipLabel, DescribeResult]], name: str | None
) -> list[str]:
    """Per backend: how often the summary names the pet on clips labelled with a dog,
    and how often it names it on clips without one (always wrong)."""
    if not name:
        return []
    key = fold(name)
    stats: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # dog clips, named, wrong
    for backend, label, result in rows:
        if result.description is None:
            continue
        named = key in re.findall(r"\w+", fold(result.description.summary))
        if "dog" in label.animals:
            stats[backend][0] += 1
            stats[backend][1] += named
        elif named:
            stats[backend][2] += 1
    lines = [f"{name} in the summary (only models with the reference photos know the name):"]
    for backend, (dogs, hits, wrong) in stats.items():
        lines.append(
            f"  {backend:<30} named on {hits}/{dogs} clips with a dog · "
            f"on clips without a dog {wrong}"
        )
    return lines


def _done_pairs(path: Path) -> set[tuple[str, str]]:
    if not path.is_file():
        return set()
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return {
            (row["clip"], row["backend"])
            for row in csv.DictReader(handle)
            if row.get("status") in ("ok", "invalid")
        }


def _write_labels(path: Path, clips: Sequence[RatedClip]) -> None:
    fields = [*LABEL_FIELDS, "verdict", "conflict", "author"]
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for c in clips:
            writer.writerow({
                "clip": c.rel_path,
                "people_outside": c.label.people_outside,
                "people_inside": c.label.people_inside,
                "animals": ";".join(sorted(c.label.animals)),
                "vehicles": "yes" if c.label.vehicles else "",
                "package": "yes" if c.label.package else "",
                "unusual": "yes" if c.label.unusual else "",
                "notes": c.record.note or "",
                "verdict": "correct" if c.record.correct else "wrong",
                "conflict": "yes" if c.conflict else "",
                "author": c.record.author or "",
            })  # fmt: skip


def _price_flag(config: AppConfig, backend: str) -> bool | None:
    cfg = config.describers[backend]
    return cfg.pricing_verified if isinstance(cfg, GeminiConfig | AnthropicConfig) else None


def print_note_issues(clips: Sequence[RatedClip], config: AppConfig) -> int:
    """Print the ratings whose comment contradicts their fields; returns how many."""
    names = list(config.web.people) if config.web is not None else []
    if config.presence is not None:
        names += list(config.presence.phones)
    base = config.web.base_url.rstrip("/") if config.web is not None else ""
    pet = config.reference_photos.name if config.reference_photos is not None else None
    flagged = [(c, note_issues(c.record, names, pet)) for c in clips]
    flagged = [(c, issues) for c, issues in flagged if issues]
    if not flagged:
        print("Comments: consistent with the rated fields.")
        return 0
    print(f"\nComments that contradict the rated fields ({len(flagged)} clips):")
    for clip, issues in flagged:
        r = clip.record
        when = (
            r.recorded_at_utc.astimezone(config.tz).strftime("%d/%m %H:%M")
            if r.recorded_at_utc
            else "?"
        )
        f = r.facts
        fields = (
            f"fuori {f.people_outside}, dentro {f.people_inside}, "
            f"animali {','.join(f.animals) or '-'}, veicoli {'sì' if f.vehicles else 'no'}, "
            f"pacco {'sì' if f.package else 'no'}"
        )
        print(f"- {when} {r.camera or ''} · {r.author or '?'} · «{r.note}»")
        print(f"  campi: {fields}")
        for issue in issues:
            print(f"  ⚠️ {issue}")
        if base:
            print(f"  {base}/clip/{r.clip_id}")
    return len(flagged)


def run(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpx2", "openai", "google_genai", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.env_file.is_file():
        load_dotenv(args.env_file)
    try:
        config = load_config(args.config)
        names = (
            [n.strip() for n in args.backends.split(",") if n.strip()]
            if args.backends
            else list(config.phase0a.backends)
        )
        unknown = [n for n in names if n not in config.describers]
        if unknown:
            raise ConfigError(f"unknown backends: {unknown} (see describers: in config.yaml)")
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2

    db = Database(config.paths.db_path)
    try:
        clips = rated_clips(db.feedback_list(), config.paths.archive_dir, args.only)
    finally:
        db.close()
    if args.limit is not None:
        clips = clips[: args.limit]
    wrong = sum(not c.record.correct for c in clips)
    conflicts = sum(c.conflict for c in clips)
    disagree = f", {conflicts} with raters disagreeing (latest rating used)" if conflicts else ""
    print(
        f"Rated clips in the archive: {len(clips)} ({wrong} 👎, {len(clips) - wrong} 👍){disagree}"
    )
    total = 0.0
    for name in names:
        est = estimate_cost(config, name, len(clips))
        total += est or 0.0
        cost = "free (local)" if est is None else f"~${est:.2f}"
        print(f"  {name:<30} {config.describers[name].model:<28} {cost}")
    print(f"Estimated total: ~${total:.2f} (rough: thinking can change it a lot)")
    if print_note_issues(clips, config) and not args.yes and not args.list:
        print("Fix those ratings in the app first, or answer y to go on with them as they are.")
    if args.list or args.check_notes or not clips:
        return 0 if clips else 1
    if (
        not args.yes
        and total > 0
        and input("Proceed? [y/N] ").strip().lower() not in ("y", "s", "yes", "si", "sì")
    ):
        print("Nothing spent.")
        return 0

    describers = _build_describers(config, names)
    if not describers:
        logger.error("no backend available, nothing to do")
        return 1
    base: Path = args.out or Path("results") / f"compare_{len(clips)}clips"
    base.parent.mkdir(parents=True, exist_ok=True)
    csv_path = base.with_suffix(".csv")
    done = _done_pairs(csv_path)
    _write_labels(base.with_name(base.name + "_labels.csv"), clips)
    need_keyframes = any(d.input_mode == "keyframes" for d in describers)
    labels = {c.rel_path: c.label for c in clips}
    references = reference_photos_for(config)
    with_photos = [d.name for d in describers if d.use_reference_photos]
    if with_photos and not references.photos:
        logger.warning(
            "%s should get reference photos but none were loaded: they run without them "
            "(check reference_photos in config.yaml)",
            ", ".join(with_photos),
        )

    results: dict[str, list[DescribeResult]] = defaultdict(list)
    scored: list[tuple[str, Observation, Observation | None]] = []
    species_rows: list[tuple[str, ClipLabel, DescribeResult]] = []
    new_file = not csv_path.is_file()
    with csv_path.open("a", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        if new_file:
            writer.writeheader()
        for index, clip in enumerate(clips, start=1):
            todo = [d for d in describers if (clip.rel_path, d.name) not in done]
            if not todo:
                continue
            try:
                prepared = _prepare(clip, config, need_keyframes, references)
            except MediaError as exc:
                logger.error("[%d/%d] skipping %s: %s", index, len(clips), clip.rel_path, exc)
                continue
            expected = _expected(prepared, labels, config)
            request = DescribeRequest(prepared.path, prepared.context, prepared.keyframes)
            for describer in todo:
                result = describer.describe(request)
                results[describer.name].append(result)
                writer.writerow(_row(prepared, result, _price_flag(config, describer.name), config))
                handle.flush()
                if expected is not None:
                    scored.append((describer.name, expected, _observed(prepared, result, config)))
                species_rows.append((describer.name, clip.label, result))
                outcome = result.description.summary if result.description else result.error
                logger.info("[%d/%d] %s | %s | $%.5f | %s", index, len(clips), clip.rel_path,
                            describer.name, result.cost_usd, outcome)  # fmt: skip

    if results:
        _print_summary(results)
    if scored:
        scores = score(scored)
        print("\n" + format_metrics(scores, len(clips)))
        write_metrics_csv(base.with_name(base.name + "_metrics.csv"), scores)
    pet = config.reference_photos.name if config.reference_photos is not None else None
    for line in [*species_report(species_rows), *name_report(species_rows, pet)]:
        print(line)
    unverified = [n for n in results if _price_flag(config, n) is False]
    if unverified:
        print(f"Prices not verified on official pages for: {', '.join(unverified)}")
    print(f"\nResults: {csv_path}\nLabels: {base.name}_labels.csv (rescore.py --labels)")
    if done:
        print(f"{len(done)} clip x backend pairs were already in {csv_path.name} and were skipped "
              "(metrics above cover this run only: use rescore.py for all rows).")  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(run())
