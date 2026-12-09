from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.report import clips_per_day, csv_summary
from blink_describer.storage import Database


def test_csv_summary(tmp_path: Path) -> None:
    path = tmp_path / "watch.csv"
    path.write_text(
        "clip,recorded_at_utc,stable_delay_s\n"
        "a,2026-12-07T20:00:00+00:00,18.0\n"
        "b,2026-12-07T21:00:00+00:00,21.0\n"
        "c,2026-12-07T22:00:00+00:00,\n"
    )
    text = csv_summary(path)
    assert "3 clips" in text and "median 20 s" in text and "without delay: 1" in text
    assert "not found" in csv_summary(tmp_path / "missing.csv")


def test_clips_per_day(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    start = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)  # 10:00 New York
    for i, hours in enumerate((0, 1, 5)):
        at = start + timedelta(hours=hours)
        db.ledger_observe(f"r{i}", 1, 1.0, at)
        db.add_clip(
            camera="Deck",
            recorded_at_utc=at,
            duration_s=4,
            rel_path=f"r{i}",
            archive_path=tmp_path / f"{i}.mp4",
            size_bytes=1,
            sha256="x",
            source="t",
            now=at,
        )
    db.close()
    [line] = clips_per_day(tmp_path / "db.sqlite", "America/New_York")
    assert line == "2026-12-08: 3 clips, 10:00-15:00, longest gap 4.0 h"
