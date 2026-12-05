"""Phase 0a: compare describers on the same folder of real Blink clips.

Runs every configured backend (local model via LM Studio, Gemini models with native
video or with the same keyframes) on each clip and writes one CSV row per
clip x backend, flushed as it goes so a crash keeps partial results. Each row also
says whether the clip would trigger a notification under the configured policy.
Prints a per-backend summary (success rate, latency, tokens, cost) at the end and,
with ``--labels``, precision and recall against hand-written labels.

Usage::

    uv run python experiments/phase0a_describe.py --check
    uv run python experiments/phase0a_describe.py --clips ~/blink-sample --init-labels labels.csv
    uv run python experiments/phase0a_describe.py --clips ~/blink-sample --labels labels.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import statistics
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from blink_describer.clips import parse_clip_path
from blink_describer.config import AppConfig, ConfigError, GeminiConfig, load_config
from blink_describer.describers.base import (
    BaseDescriber,
    DescribeRequest,
    DescriberError,
    DescribeResult,
)
from blink_describer.describers.factory import build_describer
from blink_describer.describers.prompt import ClipContext
from blink_describer.evaluation import (
    CHECKS,
    BackendScore,
    ClipLabel,
    LabelError,
    Observation,
    find_label,
    load_labels,
    score,
    write_label_template,
    write_metrics_csv,
)
from blink_describer.media import Keyframe, MediaError, extract_keyframes, probe
from blink_describer.rules.policy import decide, decide_for_description

logger = logging.getLogger("phase0a")

CLIPS_PER_DAY_FOR_PROJECTION = 50
DAYS_PER_MONTH = 30

CSV_FIELDS = [
    "clip",
    "camera",
    "location",
    "recorded_at_local",
    "duration_s",
    "size_bytes",
    "has_audio",
    "backend",
    "provider",
    "model",
    "input_mode",
    "status",
    "error",
    "attempts",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cost_usd",
    "pricing_verified",
    "summary",
    "people_count",
    "people_indoor_visible",
    "vehicles",
    "animals",
    "package",
    "activity",
    "unusual",
    "confidence",
    "notify",
    "notify_reasons",
    "raw_text",
]


@dataclass(frozen=True)
class PreparedClip:
    path: Path
    rel_path: str
    context: ClipContext
    size_bytes: int
    has_audio: bool
    keyframes: Sequence[Keyframe]


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--clips", type=Path, help="folder with .mp4 clips (searched recursively)")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--out", type=Path, help="CSV path (default: results/phase0a_<ts>.csv)")
    parser.add_argument("--backends", help="comma-separated subset of phase0a.backends")
    parser.add_argument("--limit", type=int, help="process at most N clips")
    parser.add_argument(
        "--save-keyframes",
        action="store_true",
        help="save extracted keyframes next to the CSV, to judge results by eye",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="only check that each backend is reachable and its model exists, then exit",
    )
    parser.add_argument("--labels", type=Path, help="labels CSV: score each backend against it")
    parser.add_argument(
        "--init-labels",
        type=Path,
        metavar="PATH",
        help="write an empty labels CSV listing every clip under --clips, then exit",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if not args.check and args.clips is None:
        parser.error("--clips is required unless --check is given")
    if args.init_labels is not None and args.labels is not None:
        parser.error("--init-labels and --labels are mutually exclusive")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be >= 1")
    return args


def _select_backends(config: AppConfig, override: str | None) -> list[str]:
    if override is None:
        return list(config.phase0a.backends)
    selected = [name.strip() for name in override.split(",") if name.strip()]
    unknown = [name for name in selected if name not in config.describers]
    if unknown:
        raise ConfigError(f"unknown backends: {unknown}")
    return selected


def _build_describers(config: AppConfig, names: Sequence[str]) -> list[BaseDescriber]:
    describers: list[BaseDescriber] = []
    for name in names:
        try:
            describer = build_describer(name, config)
        except DescriberError as exc:
            logger.error("skipping %s: %s", name, exc)
            continue
        if describer.is_available():
            logger.info("%s ready (%s, %s)", name, describer.model, describer.input_mode)
            describers.append(describer)
        else:
            logger.error("skipping %s: not available", name)
    return describers


def _discover_clips(folder: Path, limit: int | None) -> list[Path]:
    clips = sorted(p for p in folder.rglob("*") if p.suffix.lower() == ".mp4" and p.is_file())
    return clips[:limit] if limit is not None else clips


def _prepare_clip(path: Path, root: Path, config: AppConfig, need_keyframes: bool) -> PreparedClip:
    info = probe(path)
    name = parse_clip_path(path)
    recorded_local = (
        name.recorded_at_utc.astimezone(config.tz) if name.recorded_at_utc is not None else None
    )
    context = ClipContext(
        camera=name.camera,
        location=config.camera_location(name.camera),
        recorded_at_local=recorded_local,
        duration_s=info.duration_s,
    )
    keyframes: Sequence[Keyframe] = ()
    if need_keyframes:
        media = config.media
        keyframes = extract_keyframes(
            path,
            info.duration_s,
            media.keyframes,
            media.keyframe_max_width,
            media.keyframe_jpeg_quality,
        )
    return PreparedClip(
        path=path,
        rel_path=path.relative_to(root).as_posix(),
        context=context,
        size_bytes=info.size_bytes,
        has_audio=info.has_audio,
        keyframes=keyframes,
    )


def _save_keyframes(clip: PreparedClip, out_dir: Path) -> None:
    target = out_dir / clip.rel_path.replace("/", "__").removesuffix(".mp4")
    target.mkdir(parents=True, exist_ok=True)
    for index, frame in enumerate(clip.keyframes, start=1):
        (target / f"frame_{index:02d}_{frame.timestamp_s:05.1f}s.jpg").write_bytes(frame.jpeg)


def _row(
    clip: PreparedClip,
    result: DescribeResult,
    pricing_verified: bool | None,
    config: AppConfig,
) -> dict[str, Any]:
    ctx = clip.context
    desc = result.description
    decision = (
        decide_for_description(config.notifications, desc, ctx.recorded_at_local) if desc else None
    )
    status = "ok" if result.ok else ("invalid" if result.raw_text is not None else "error")
    return {
        "clip": clip.rel_path,
        "camera": ctx.camera or "",
        "location": ctx.location or "",
        "recorded_at_local": ctx.recorded_at_local.isoformat() if ctx.recorded_at_local else "",
        "duration_s": round(ctx.duration_s, 2),
        "size_bytes": clip.size_bytes,
        "has_audio": clip.has_audio,
        "backend": result.backend,
        "provider": result.provider,
        "model": result.model,
        "input_mode": result.input_mode,
        "status": status,
        "error": result.error or "",
        "attempts": result.attempts,
        "latency_ms": result.latency_ms,
        "input_tokens": result.usage.input_tokens,
        "output_tokens": result.usage.output_tokens,
        "thinking_tokens": result.usage.thinking_tokens,
        "cost_usd": f"{result.cost_usd:.6f}",
        "pricing_verified": "" if pricing_verified is None else pricing_verified,
        "summary": desc.summary if desc else "",
        "people_count": desc.people_count if desc else "",
        "people_indoor_visible": desc.people_indoor_visible if desc else "",
        "vehicles": json.dumps(desc.vehicles) if desc else "",
        "animals": json.dumps(desc.animals) if desc else "",
        "package": desc.package if desc else "",
        "activity": desc.activity if desc else "",
        "unusual": desc.unusual if desc else "",
        "confidence": desc.confidence if desc else "",
        "notify": decision.notify if decision else "",
        "notify_reasons": ";".join(decision.reasons) if decision else "",
        "raw_text": result.raw_text or "",
    }


def _percentile(values: Sequence[float], pct: float) -> float:
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[int(pct) - 1]


def _print_summary(results: dict[str, list[DescribeResult]]) -> None:
    header = (
        f"{'backend':<28} {'n':>3} {'ok':>3} {'inv':>3} {'err':>3} {'retry':>5} "
        f"{'p50 ms':>8} {'p90 ms':>8} {'in tok':>8} {'out tok':>8} "
        f"{'$/clip':>9} {'$ total':>9} {'$/month*':>9}"
    )
    print("\n" + header)
    print("-" * len(header))
    for backend, items in results.items():
        n = len(items)
        ok = sum(r.ok for r in items)
        invalid = sum(not r.ok and r.raw_text is not None for r in items)
        errors = n - ok - invalid
        retried = sum(r.attempts > 1 for r in items)
        latencies = [float(r.latency_ms) for r in items]
        total_cost = sum(r.cost_usd for r in items)
        per_clip = total_cost / n
        mean_in = statistics.fmean(r.usage.input_tokens for r in items)
        mean_out = statistics.fmean(r.usage.output_tokens + r.usage.thinking_tokens for r in items)
        monthly = per_clip * CLIPS_PER_DAY_FOR_PROJECTION * DAYS_PER_MONTH
        print(
            f"{backend:<28} {n:>3} {ok:>3} {invalid:>3} {errors:>3} {retried:>5} "
            f"{_percentile(latencies, 50):>8.0f} {_percentile(latencies, 90):>8.0f} "
            f"{mean_in:>8.0f} {mean_out:>8.0f} "
            f"{per_clip:>9.5f} {total_cost:>9.4f} {monthly:>9.2f}"
        )
    print(
        f"* projection at {CLIPS_PER_DAY_FOR_PROJECTION} clips/day x {DAYS_PER_MONTH} days; "
        "out tok includes thinking tokens (billed as output)."
    )


def _observed(clip: PreparedClip, result: DescribeResult, config: AppConfig) -> Observation | None:
    desc = result.description
    if desc is None:
        return None
    decision = decide_for_description(config.notifications, desc, clip.context.recorded_at_local)
    return Observation(
        person_outside=desc.people_count > 0,
        person_inside=desc.people_indoor_visible > 0,
        animal=bool(desc.animals),
        vehicle=bool(desc.vehicles),
        package=desc.package,
        notify=decision.notify,
    )


def _expected(
    clip: PreparedClip, labels: dict[str, ClipLabel], config: AppConfig
) -> Observation | None:
    label = find_label(labels, clip.rel_path)
    if label is None:
        return None
    decision = decide(
        config.notifications,
        people_outside=label.people_outside,
        people_inside=label.people_inside,
        has_vehicles=bool(label.vehicles),
        has_animals=bool(label.animals),
        package=label.package,
        unusual=label.unusual,
        recorded_at_local=clip.context.recorded_at_local,
    )
    return Observation(
        person_outside=label.people_outside > 0,
        person_inside=label.people_inside > 0,
        animal=bool(label.animals),
        vehicle=bool(label.vehicles),
        package=label.package,
        notify=decision.notify,
    )


def _fmt_ratio(value: float | None) -> str:
    return "  -" if value is None else f"{value:.2f}"


def _print_metrics(scores: dict[str, BackendScore], labelled_clips: int) -> None:
    print(f"\nAccuracy vs labels ({labelled_clips} labelled clips), precision/recall per check:")
    header = f"{'backend':<28} {'failed':>6} " + " ".join(f"{c:>15}" for c in CHECKS)
    print(header)
    print("-" * len(header))
    for backend, result in scores.items():
        pairs = [
            f"{_fmt_ratio(result.checks[c].precision)}/{_fmt_ratio(result.checks[c].recall)}"
            for c in CHECKS
        ]
        cells = " ".join(f"{pair:>15}" for pair in pairs)
        print(f"{backend:<28} {result.failed:>6} {cells}")
    print(
        "precision = of the clips the model flagged, share that were right; "
        "recall = of the real cases, share the model caught. '-' = no cases."
    )


def run(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # Keep SDK request logs (which may include URLs) out of normal output.
    for noisy in ("httpx", "httpx2", "openai", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if args.init_labels is not None:
        root = args.clips.expanduser().resolve()
        rel = [p.relative_to(root).as_posix() for p in _discover_clips(root, args.limit)]
        try:
            write_label_template(args.init_labels, rel)
        except LabelError as exc:
            logger.error("%s", exc)
            return 2
        print(f"Wrote {len(rel)} clips to {args.init_labels}: fill it in, then use --labels.")
        return 0

    if args.env_file.exists():
        load_dotenv(args.env_file)
    try:
        config = load_config(args.config)
        backend_names = _select_backends(config, args.backends)
        labels = load_labels(args.labels) if args.labels is not None else None
    except (ConfigError, LabelError) as exc:
        logger.error("%s", exc)
        return 2

    describers = _build_describers(config, backend_names)
    if args.check:
        return 0 if len(describers) == len(backend_names) else 1
    if not describers:
        logger.error("no backend available, nothing to do")
        return 1

    clips_root: Path = args.clips.expanduser().resolve()
    clips = _discover_clips(clips_root, args.limit)
    if not clips:
        logger.error("no .mp4 files under %s", clips_root)
        return 1

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path: Path = args.out or Path("results") / f"phase0a_{run_id}.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    keyframes_dir = out_path.parent / f"{out_path.stem}_keyframes"
    need_keyframes = args.save_keyframes or any(d.input_mode == "keyframes" for d in describers)
    pricing_flags: dict[str, bool | None] = {
        name: cfg.pricing_verified if isinstance(cfg, GeminiConfig) else None
        for name, cfg in config.describers.items()
    }

    results: dict[str, list[DescribeResult]] = defaultdict(list)
    scored: list[tuple[str, Observation, Observation | None]] = []
    labelled_clips = 0
    no_timestamp = 0
    unknown_cameras: set[str] = set()
    logger.info("%d clips x %d backends -> %s", len(clips), len(describers), out_path)
    with out_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for clip_index, clip_path in enumerate(clips, start=1):
            try:
                clip = _prepare_clip(clip_path, clips_root, config, need_keyframes)
            except MediaError as exc:
                logger.error("[%d/%d] skipping %s: %s", clip_index, len(clips), clip_path, exc)
                continue
            if args.save_keyframes:
                _save_keyframes(clip, keyframes_dir)
            if clip.context.recorded_at_local is None:
                no_timestamp += 1
            if clip.context.camera and clip.context.location is None:
                unknown_cameras.add(clip.context.camera)
            expected = _expected(clip, labels, config) if labels is not None else None
            if expected is not None:
                labelled_clips += 1

            request = DescribeRequest(
                clip_path=clip.path, context=clip.context, keyframes=clip.keyframes
            )
            for describer in describers:
                result = describer.describe(request)
                results[describer.name].append(result)
                writer.writerow(_row(clip, result, pricing_flags.get(describer.name), config))
                handle.flush()
                if expected is not None:
                    scored.append((describer.name, expected, _observed(clip, result, config)))
                outcome = result.description.summary if result.description else result.error
                logger.info(
                    "[%d/%d] %s | %s | %d ms | $%.5f | %s",
                    clip_index,
                    len(clips),
                    clip.rel_path,
                    describer.name,
                    result.latency_ms,
                    result.cost_usd,
                    outcome,
                )

    if results:
        _print_summary(results)
    if labels is not None:
        if scored:
            scores = score(scored)
            _print_metrics(scores, labelled_clips)
            metrics_path = out_path.with_name(f"{out_path.stem}_metrics.csv")
            write_metrics_csv(metrics_path, scores)
            print(f"Metrics CSV: {metrics_path}")
        else:
            print("No clip matched the labels file: check the clip paths in it.")
    if no_timestamp:
        print(
            f"WARNING: {no_timestamp} clips have no timestamp (copy them with the "
            "blink/YY-MM/YY-MM-DD/ folders): time context and night rules were not applied."
        )
    if unknown_cameras:
        print(
            f"WARNING: cameras missing from config 'cameras': {', '.join(sorted(unknown_cameras))}"
        )
    unverified = [name for name in results if pricing_flags.get(name) is False]
    if unverified:
        print(f"Pricing not verified on official pages for: {', '.join(unverified)}")
    print(f"\nCSV: {out_path}")
    if args.save_keyframes:
        print(f"Keyframes: {keyframes_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(run())
