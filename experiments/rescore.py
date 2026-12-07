"""Recompute Phase 0a metrics from an existing results CSV, without calling any model.

Useful after fixing labels or changing the notification policy: the predictions in
the CSV are scored again against ``labels.csv`` with the policy in ``config.yaml``.
Also reports, for clips where both the labels and the model see an animal, how often
the species match.

Describer chains are simulated from the same rows (every backend ran on every clip):
by default ``pipeline.chain`` from the config, plus the same chain without local
describers (gaming PC off). ``--chain a,b,c`` adds more.

Usage::

    uv run python experiments/rescore.py --results results/phase0a_<ts>.csv --labels labels.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from blink_describer.config import (
    AppConfig,
    ConfigError,
    NotificationPolicyConfig,
    OpenAICompatibleConfig,
    load_config,
)
from blink_describer.evaluation import (
    ClipLabel,
    LabelError,
    Observation,
    find_label,
    format_metrics,
    load_labels,
    score,
    write_metrics_csv,
)
from blink_describer.rules.policy import decide


def _tags(cell: str) -> frozenset[str]:
    if not cell:
        return frozenset()
    try:
        values = json.loads(cell)
    except json.JSONDecodeError:
        return frozenset()
    return frozenset(str(v).strip().lower() for v in values if str(v).strip())


def _count(cell: str) -> int:
    try:
        return int(cell)
    except ValueError:
        return 0


def _expected(
    label: ClipLabel, when: datetime | None, policy: NotificationPolicyConfig
) -> Observation:
    notify = decide(
        policy,
        people_outside=label.people_outside,
        people_inside=label.people_inside,
        has_vehicles=bool(label.vehicles),
        has_animals=bool(label.animals),
        package=label.package,
        unusual=label.unusual,
        recorded_at_local=when,
    ).notify
    return Observation(
        person_outside=label.people_outside > 0,
        person_inside=label.people_inside > 0,
        animal=bool(label.animals),
        vehicle=bool(label.vehicles),
        package=label.package,
        notify=notify,
    )


def _predicted(
    row: dict[str, str], when: datetime | None, policy: NotificationPolicyConfig
) -> Observation | None:
    if row.get("status") != "ok":
        return None
    outside, inside = _count(row["people_count"]), _count(row["people_indoor_visible"])
    animals, vehicles = _tags(row["animals"]), _tags(row["vehicles"])
    package, unusual = row["package"] == "True", row["unusual"] == "True"
    notify = decide(
        policy,
        people_outside=outside,
        people_inside=inside,
        has_vehicles=bool(vehicles),
        has_animals=bool(animals),
        package=package,
        unusual=unusual,
        recorded_at_local=when,
    ).notify
    return Observation(
        person_outside=outside > 0,
        person_inside=inside > 0,
        animal=bool(animals),
        vehicle=bool(vehicles),
        package=package,
        notify=notify,
    )


def _row_is_quiet(row: dict[str, str]) -> bool:
    return not (
        _count(row["people_count"])
        or _count(row["people_indoor_visible"])
        or _tags(row["animals"])
        or _tags(row["vehicles"])
        or row["package"] == "True"
        or row["unusual"] == "True"
    )


def _simulate_chain(
    chain: Sequence[str],
    by_backend: dict[str, dict[str, str]],
    escalate_when: str,
    policy: NotificationPolicyConfig,
    when: datetime | None,
) -> tuple[dict[str, str] | None, float, bool]:
    """(final row, cost, sent to cloud) for one clip, with the chain's escalation rule."""
    final: dict[str, str] | None = None
    cost = 0.0
    cloud = False
    for backend in chain:
        row = by_backend.get(backend)
        if row is None:
            continue
        cost += float(row.get("cost_usd") or 0)
        cloud = cloud or row.get("provider") != "openai_compatible"
        if row.get("status") != "ok":
            continue
        final = row
        if escalate_when == "quiet":
            escalate = _row_is_quiet(row)
        elif escalate_when == "no_notify":
            predicted = _predicted(row, when, policy)
            escalate = predicted is None or not predicted.notify
        else:
            escalate = False
        if not escalate:
            break
    return final, cost, cloud


def _chains_to_simulate(config: AppConfig, extra: Sequence[str]) -> list[list[str]]:
    chains = [[name.strip() for name in spec.split(",") if name.strip()] for spec in extra]
    if config.pipeline is not None:
        chain = list(config.pipeline.chain)
        chains.append(chain)
        cloud_only = [
            name
            for name in chain
            if not isinstance(config.describers.get(name), OpenAICompatibleConfig)
        ]
        if cloud_only and cloud_only != chain:
            chains.append(cloud_only)
    return chains


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--results", type=Path, required=True, help="phase0a results CSV")
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument(
        "--chain", action="append", default=[], help="extra chain to simulate, e.g. a,b,c"
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        policy = config.notifications
        labels = load_labels(args.labels)
    except (ConfigError, LabelError) as exc:
        print(exc, file=sys.stderr)
        return 2

    with args.results.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))

    scored: list[tuple[str, Observation, Observation | None]] = []
    species: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [both saw animal, match]
    labelled: set[str] = set()
    unmatched: set[str] = set()
    for row in rows:
        label = find_label(labels, row["clip"])
        if label is None:
            unmatched.add(row["clip"])
            continue
        labelled.add(row["clip"])
        stamp = row.get("recorded_at_local") or ""
        when = datetime.fromisoformat(stamp) if stamp else None
        predicted = _predicted(row, when, policy)
        scored.append((row["backend"], _expected(label, when, policy), predicted))
        if predicted is not None and label.animals and predicted.animal:
            species[row["backend"]][0] += 1
            if label.animals & _tags(row["animals"]):
                species[row["backend"]][1] += 1

    if not scored:
        print("No clip in the results matched the labels file.", file=sys.stderr)
        return 1

    per_clip: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
    for row in rows:
        per_clip[row["clip"]][row["backend"]] = row
    chain_costs: list[tuple[str, float, int, int]] = []
    escalate_when = config.pipeline.escalate_when if config.pipeline else "no_notify"
    for chain in _chains_to_simulate(config, args.chain):
        name = "chain:" + ">".join(chain)
        total_cost, sent, clips = 0.0, 0, 0
        for clip, by_backend in per_clip.items():
            label = find_label(labels, clip)
            if label is None:
                continue
            any_row = next(iter(by_backend.values()))
            stamp = any_row.get("recorded_at_local") or ""
            when = datetime.fromisoformat(stamp) if stamp else None
            final, cost, cloud = _simulate_chain(chain, by_backend, escalate_when, policy, when)
            total_cost, sent, clips = total_cost + cost, sent + cloud, clips + 1
            predicted = _predicted(final, when, policy) if final is not None else None
            scored.append((name, _expected(label, when, policy), predicted))
            if final is not None and predicted is not None and label.animals and predicted.animal:
                species[name][0] += 1
                if label.animals & _tags(final["animals"]):
                    species[name][1] += 1
        chain_costs.append((name, total_cost, sent, clips))
    scores = score(scored)
    print(format_metrics(scores, len(labelled)))
    print("\nAnimal species (clips where labels and model both see an animal):")
    width = max(len(name) for name in scores)
    for backend in scores:
        both, match = species[backend]
        share = f"{match / both:.2f}" if both else "  -"
        print(f"  {backend:<{width}} {match}/{both} species match ({share})")
    if chain_costs:
        print("\nSimulated chains (cost projected at 50 clips/day):")
        for name, total_cost, sent, clips in chain_costs:
            monthly = total_cost / clips * 1500 if clips else 0.0
            print(f"  {name}: ${monthly:.2f}/month, {sent}/{clips} clips sent to the cloud")
    if unmatched:
        print(f"\n{len(unmatched)} clips in the results have no label row.")
    out = args.results.with_name(f"{args.results.stem}_metrics_rescored.csv")
    write_metrics_csv(out, scores)
    print(f"\nMetrics CSV: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
