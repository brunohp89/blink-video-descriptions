from __future__ import annotations

import gzip
import json
import sqlite3
import tarfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.backup import OK_KEY, SETTING, Backup, BackupError, clip_day_patterns
from blink_describer.config import AppConfig, BackupConfig, load_config
from blink_describer.health import HealthMonitor
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 10, 9, 15, tzinfo=UTC)  # 04:15 New York


class FakeRclone:
    """Records the rclone calls; keeps what `copy` uploads and answers `lsf`/`about`."""

    def __init__(self, snapshots: Sequence[str] = (), clip_days: Sequence[str] = ()) -> None:
        self.calls: list[list[str]] = []
        self.snapshots = list(snapshots)
        self.clip_days = list(clip_days)
        self.free: float | None = 50e9
        self.uploaded: dict[str, list[str]] = {}
        self.fail_on: str | None = None

    def __call__(self, args: Sequence[str]) -> str:
        args = list(args)
        self.calls.append(args)
        if self.fail_on and args[1] == self.fail_on:
            raise BackupError(f"rclone {args[1]}: Failed to create file system")
        if args[1] == "copy":
            source = Path(args[2])
            self.uploaded[args[3]] = sorted(p.name for p in source.rglob("*") if p.is_file())
            if args[3].endswith("snapshots/2026-12-10"):  # keep a copy to inspect it
                for p in source.iterdir():
                    (source.parent.parent / f"uploaded-{p.name}").write_bytes(p.read_bytes())
        if args[1] == "lsf":
            if args[-1].endswith("snapshots"):
                return "".join(f"{s}/\n" for s in self.snapshots)
            out = ""
            for day in self.clip_days:
                y, m, d = day.split("/")
                out += f"{y}/\n{y}/{m}/\n{y}/{m}/{d}/\n"
            return out
        if args[1] == "about":
            if self.free is None:
                raise BackupError("about not supported")
            return json.dumps({"total": 100e9, "free": self.free})
        return ""


def _setup(tmp_path: Path, **backup: object) -> tuple[AppConfig, Database]:
    base = load_config(ROOT / "config.example.yaml")
    etc = tmp_path / "etc"
    (etc / "cloudflared").mkdir(parents=True)
    (etc / "cloudflared" / "cert.pem").write_text("cert")
    (etc / "web.env").write_text("WEB_PASSWORD_HASH=x\n")
    (etc / "blink-web.service").write_text("[Unit]\n")
    cfg = BackupConfig(
        files=[str(etc / "web.env"), str(etc / "cloudflared"), str(etc / "blink-*"),
               str(etc / "missing.conf")],
        staging_dir=tmp_path / "staging",
        **backup,  # type: ignore[arg-type]
    )  # fmt: skip
    config = base.model_copy(
        update={
            "paths": base.paths.model_copy(update={"data_dir": tmp_path / "data"}),
            "backup": cfg,
        }
    )
    db = Database(config.paths.db_path)
    db.set_setting("hello", "world")
    return config, db


def test_snapshot_uploads_settings_and_consistent_database(tmp_path: Path) -> None:
    config, db = _setup(tmp_path, clip_days=0)
    rclone = FakeRclone(snapshots=["2026-11-01", "2026-11-20", "2026-12-09", "notes"])
    result = Backup(config, db, runner=rclone, now=lambda: NOW).run()

    assert result.status == "done" and result.snapshot == "2026-12-10"
    assert rclone.uploaded["blinkcrypt:snapshots/2026-12-10"] == ["db.sqlite.gz", "files.tar.gz"]
    assert result.files == 3 and result.missing == [str(tmp_path / "etc" / "missing.conf")]
    # Only the snapshot older than 30 days goes; other folders are left alone.
    assert ["rclone", "purge", "blinkcrypt:snapshots/2026-11-01"] in rclone.calls
    assert result.removed_snapshots == 1
    assert not (tmp_path / "staging" / "current").exists()  # secrets not left behind

    with tarfile.open(tmp_path / "uploaded-files.tar.gz") as tar:
        names = tar.getnames()
    assert str(tmp_path / "etc" / "web.env").lstrip("/") in names
    assert str(tmp_path / "etc" / "cloudflared" / "cert.pem").lstrip("/") in names
    restored = tmp_path / "restored.sqlite"
    restored.write_bytes(gzip.decompress((tmp_path / "uploaded-db.sqlite.gz").read_bytes()))
    conn = sqlite3.connect(restored)
    value = conn.execute("SELECT value FROM settings WHERE key = 'hello'").fetchone()
    conn.close()
    assert value == ("world",)
    assert db.get_setting(OK_KEY) is not None
    assert json.loads(db.get_setting(SETTING) or "{}")["status"] == "done"


def test_recent_clips_are_mirrored_and_old_days_removed(tmp_path: Path) -> None:
    assert clip_day_patterns(NOW.date(), 2) == ["/2026/12/10/**", "/2026/12/09/**"]
    config, db = _setup(tmp_path, clip_days=3, bwlimit="2M")
    rclone = FakeRclone(clip_days=["2026/12/01", "2026/12/08", "2026/12/10"])
    result = Backup(config, db, runner=rclone, now=lambda: NOW).run()

    assert result.status == "done" and result.clip_days == 3
    copy = next(c for c in rclone.calls if c[1] == "copy" and c[3] == "blinkcrypt:clips")
    assert copy[2] == str(config.paths.archive_dir)
    assert copy.count("--include") == 3 and "/2026/12/08/**" in copy
    assert copy[-2:] == ["--bwlimit", "2M"]
    assert ["rclone", "purge", "blinkcrypt:clips/2026/12/01"] in rclone.calls
    assert ["rclone", "purge", "blinkcrypt:clips/2026/12/08"] not in rclone.calls
    assert result.removed_clip_days == 1


def test_low_drive_space_skips_clips_and_failures_are_recorded(tmp_path: Path) -> None:
    config, db = _setup(tmp_path, clip_days=30)
    rclone = FakeRclone()
    rclone.free = 1e9  # 1 GB left
    result = Backup(config, db, runner=rclone, now=lambda: NOW).run()
    assert result.status == "partial" and "1.0 GB" in result.message
    assert not any(c[1] == "copy" and c[3].endswith("clips") for c in rclone.calls)

    db.set_setting(OK_KEY, "")
    rclone = FakeRclone()
    rclone.fail_on = "copy"  # e.g. Google token revoked
    result = Backup(config, db, runner=rclone, now=lambda: NOW).run()
    assert result.status == "failed" and "Failed to create file system" in result.message
    assert not (tmp_path / "staging" / "current").exists()
    assert db.get_setting(OK_KEY) == ""


def test_health_alerts_when_backups_stop(tmp_path: Path) -> None:
    config, db = _setup(tmp_path)
    clock = [NOW]
    sent: list[str] = []

    class Notifier:
        channel = "webpush"

        def send(self, notification: object) -> None:
            sent.append(getattr(notification, "title", ""))

    monitor = HealthMonitor(
        config, db, [Notifier()], now=lambda: clock[0], is_active=lambda unit: True,
        started_at=NOW,
    )  # fmt: skip
    db.set_setting(OK_KEY, NOW.isoformat())
    for hours in (24, 24, 24):
        clock[0] += timedelta(hours=hours)
        db.set_setting("ingest_ok_at", clock[0].isoformat())
        monitor.check()
    assert "Problema: backup fermo" not in sent  # exactly 3 days: not yet
    clock[0] += timedelta(hours=1)
    db.set_setting("ingest_ok_at", clock[0].isoformat())
    monitor.check()
    assert "Problema: backup fermo" in sent
