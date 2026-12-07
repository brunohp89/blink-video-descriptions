"""Recompute Phase 0a metrics from an existing results CSV, without calling any model.

Useful after fixing labels or changing the notification policy: the predictions in
the CSV are scored again against ``labels.csv`` with the policy in ``config.yaml``.
Also reports, for clips where both the labels and the model see an animal, how often
the species match.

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

from blink_describer.config import ConfigError, NotificationPolicyConfig, load_config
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--results", type=Path, required=True, help="phase0a results CSV")
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    args = parser.parse_args(argv)

    try:
        policy = load_config(args.config).notifications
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
    scores = score(scored)
    print(format_metrics(scores, len(labelled)))
    print("\nAnimal species (clips where labels and model both see an animal):")
    for backend in scores:
        both, match = species[backend]
        share = f"{match / both:.2f}" if both else "  -"
        print(f"  {backend:<30} {match}/{both} species match ({share})")
    if unmatched:
        print(f"\n{len(unmatched)} clips in the results have no label row.")
    out = args.results.with_name(f"{args.results.stem}_metrics_rescored.csv")
    write_metrics_csv(out, scores)
    print(f"\nMetrics CSV: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
