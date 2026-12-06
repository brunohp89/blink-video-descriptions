from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from experiments.import_app_clips import main

from blink_describer.clips import parse_clip_path

# The 8 clips saved from the Blink app on Drive (2026-12-06).
APP_NAMES = [
    "Deck_2026-11-02T06_50_28.mp4",
    "Deck_2026-11-15T16_01_51.mp4",
    "Deck_2026-11-15T17_00_12.mp4",
    "Giardinolatocancello_2026-11-13T23_26_31.mp4",
    "Giardinolatocancello_2026-11-14T02_14_31.mp4",
    "Giardinolatocancello_2026-11-14T09_56_27.mp4",
    "Giardinolatocancello_2026-11-14T09_57_28.mp4",
    "Giardinopanoramico_2026-11-14T09_55_59.mp4",
]


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    src, dest = tmp_path / "Blink", tmp_path / "blink-sample"
    src.mkdir()
    for name in [*APP_NAMES, "notes.txt", "random.mp4"]:
        (src / name).write_bytes(b"x")
    return src, dest


def _imported(dest: Path) -> list[Path]:
    return sorted(dest.rglob("*.mp4"))


def test_local_names_become_utc_sm2_layout(tmp_path: Path) -> None:
    src, dest = _setup(tmp_path)
    assert main(["--src", str(src), "--dest", str(dest)]) == 0
    files = _imported(dest)
    assert len(files) == 8
    # 23:26 on Nov 13 in New York (EST, UTC-5) is 04:26 UTC on Nov 14.
    late = dest / "blink/26-11/26-11-14/04-26-31_Giardinolatocancello_901.mp4"
    assert late.exists()
    parsed = parse_clip_path(late)
    assert parsed.camera == "Giardinolatocancello"
    assert parsed.recorded_at_utc == datetime(2026, 11, 14, 4, 26, 31, tzinfo=UTC)
    # Originals are untouched and a second run overwrites nothing.
    assert len(list(src.iterdir())) == 10
    assert main(["--src", str(src), "--dest", str(dest)]) == 0
    assert len(_imported(dest)) == 8


def test_names_are_utc_and_dry_run(tmp_path: Path) -> None:
    src, dest = _setup(tmp_path)
    assert main(["--src", str(src), "--dest", str(dest), "--dry-run"]) == 0
    assert not dest.exists()
    assert main(["--src", str(src), "--dest", str(dest), "--names-are-utc"]) == 0
    assert (dest / "blink/26-11/26-11-13/23-26-31_Giardinolatocancello_901.mp4").exists()


def test_dest_inside_src_is_refused(tmp_path: Path) -> None:
    src, _ = _setup(tmp_path)
    assert main(["--src", str(src), "--dest", str(src / "out")]) == 2
