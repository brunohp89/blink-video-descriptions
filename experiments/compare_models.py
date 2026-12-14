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
from blink_describer.describers.prompt import ClipContext
from blink_describer.evaluation import (
    LABEL_FIELDS,
    ClipLabel,
    Observation,
    format_metrics,
    score,
    write_metrics_csv,
)
from blink_describer.media import MediaError, extract_keyframes, probe
from blink_describer.storage import Database, FeedbackRecord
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


def _prepare(clip: RatedClip, config: AppConfig, need_keyframes: bool) -> PreparedClip:
    info = probe(clip.path)
    when = clip.record.recorded_at_utc
    context = ClipContext(
        camera=clip.record.camera,
        location=config.camera_location(clip.record.camera),
        recorded_at_local=when.astimezone(config.tz) if when is not None else None,
        duration_s=info.duration_s,
        household=config.household,
        animal_guide=config.animal_guide,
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


def estimate_cost(config: AppConfig, backend: str, clips: int) -> float | None:
    """Rough dollars for ``clips`` clips on one backend; None for free local models."""
    cfg = config.describers[backend]
    if isinstance(cfg, OpenAICompatibleConfig):
        return None
    if isinstance(cfg, GeminiConfig) and cfg.input == "video":
        tokens_in = _EST_PROMPT_TOKENS + _EST_VIDEO_TOKENS
    else:
        tokens_in = _EST_PROMPT_TOKENS + _EST_TOKENS_PER_FRAME * config.media.keyframes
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
    if args.list or not clips:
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
                prepared = _prepare(clip, config, need_keyframes)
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
    for line in species_report(species_rows):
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
