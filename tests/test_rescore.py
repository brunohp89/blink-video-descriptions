from __future__ import annotations

import csv
from pathlib import Path

from experiments.phase0a_describe import CSV_FIELDS
from experiments.rescore import main

ROOT = Path(__file__).resolve().parents[1]
CLIP_DOG = "blink/26-12/26-12-04/17-07-59_Giardinopanoramico_009.mp4"
CLIP_EMPTY = "blink/26-12/26-12-04/20-37-20_Deck_016.mp4"


def _row(clip: str, backend: str, animals: str, status: str = "ok") -> dict[str, str]:
    row = dict.fromkeys(CSV_FIELDS, "")
    row.update(
        clip=clip,
        backend=backend,
        status=status,
        recorded_at_local="2026-12-04T12:07:59-05:00",
        people_count="0",
        people_indoor_visible="0",
        animals=animals,
        vehicles="[]",
        package="False",
        unusual="False",
    )
    return row


def test_rescore_treats_zero_as_no_tags(tmp_path: Path, capsys) -> None:
    results = tmp_path / "phase0a_x.csv"
    with results.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerow(_row(CLIP_DOG, "m", '["cat"]'))
        writer.writerow(_row(CLIP_EMPTY, "m", "[]"))
        writer.writerow(_row(CLIP_EMPTY, "bad", "", status="invalid"))
    labels = tmp_path / "labels.csv"
    labels.write_text(
        "clip;people_outside;people_inside;animals;vehicles;package;unusual;notes\n"
        f"{CLIP_DOG};0;0;dog;0;0;0;\n"
        f"{CLIP_EMPTY};0;0;0;0;0;0;nothing\n",
        encoding="utf-8",
    )
    assert (
        main(
            [
                "--results",
                str(results),
                "--labels",
                str(labels),
                "--config",
                str(ROOT / "config.example.yaml"),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "0/1 species match" in out
    metrics = list(
        csv.DictReader((tmp_path / "phase0a_x_metrics_rescored.csv").open(encoding="utf-8-sig"))
    )
    animal = next(r for r in metrics if r["backend"] == "m" and r["check"] == "animal")
    assert (animal["tp"], animal["fp"], animal["fn"], animal["tn"]) == ("1", "0", "0", "1")
    vehicle = next(r for r in metrics if r["backend"] == "m" and r["check"] == "vehicle")
    assert vehicle["tn"] == "2"
