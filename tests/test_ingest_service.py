from __future__ import annotations

import hashlib
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from blink_describer.config import load_config
from blink_describer.ingest.service import IngestService
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
RECORDED = datetime(2026, 11, 24, 21, 14, 5, tzinfo=UTC)  # matches the synthetic clip name


def _service(tmp_path: Path, volume: Path, now: datetime) -> tuple[IngestService, Database]:
    config = load_config(ROOT / "config.example.yaml")
    config = config.model_copy(
        update={
            "paths": config.paths.model_copy(
                update={"data_dir": tmp_path / "data", "image": tmp_path / "usb.img"}
            )
        }
    )
    db = Database(config.paths.db_path)

    @contextmanager
    def mount() -> Iterator[Path]:
        yield volume

    return IngestService(config, db, mount=mount, now=lambda: now), db


@pytest.fixture
def volume(tmp_path: Path, synthetic_clip: Path) -> Path:
    root = tmp_path / "volume"
    target = root / "blink" / "26-11" / "26-11-24" / synthetic_clip.name
    target.parent.mkdir(parents=True)
    shutil.copy2(synthetic_clip, target)
    return root


def test_clip_archived_after_two_stable_scans(tmp_path: Path, volume: Path) -> None:
    service, db = _service(tmp_path, volume, RECORDED + timedelta(seconds=20))
    first = service.scan_once()
    assert (first.seen, first.archived) == (1, 0)
    second = service.scan_once()
    assert (second.archived, second.queued) == (1, 1)
    archived = tmp_path / "data" / "clips" / "2026" / "11" / "24" / "21-14-05_front_001.mp4"
    assert archived.exists()
    clip = db.get_clip(1)
    assert clip.camera == "front" and clip.recorded_at_utc == RECORDED
    source = next(volume.rglob("*.mp4"))
    assert (
        hashlib.sha256(source.read_bytes()).hexdigest()
        == hashlib.sha256(archived.read_bytes()).hexdigest()
    )
    assert db.job_status(1, "describe") == "pending"
    assert service.scan_once().archived == 0  # nothing new


def test_old_clip_archived_but_not_described(tmp_path: Path, volume: Path) -> None:
    service, db = _service(tmp_path, volume, RECORDED + timedelta(days=3))
    service.scan_once()
    result = service.scan_once()
    assert (result.archived, result.queued) == (1, 0)
    assert db.job_status(1, "describe") is None


def test_unreadable_clip_waits(tmp_path: Path) -> None:
    root = tmp_path / "volume"
    bad = root / "blink" / "26-11" / "26-11-24" / "21-14-05_front_001.mp4"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"not yet a video")
    service, _ = _service(tmp_path, root, RECORDED)
    service.scan_once()
    assert service.scan_once().archived == 0


def test_scan_skipped_while_cleanup_holds_the_lock(tmp_path: Path, volume: Path) -> None:
    import json

    from blink_describer.ingest.image import image_lock

    service, db = _service(tmp_path, volume, RECORDED + timedelta(seconds=30))
    with image_lock(tmp_path / "usb.img") as held:
        assert held
        assert service.scan_once().seen == 0
    assert service.scan_once().seen == 1
    usage = json.loads(db.get_setting("image_usage") or "{}")
    assert usage["total"] > 0 and 0 <= usage["used"] <= usage["total"]
