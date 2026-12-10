from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from blink_describer.cleanup import GADGET, WATCHDOG, Cleanup
from blink_describer.config import AppConfig, load_config
from blink_describer.notifiers.base import Notification
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 13, 8, 30, tzinfo=UTC)  # Sunday 03:30 New York


@dataclass
class FakeSystemd:
    calls: list[str] = field(default_factory=list)
    fail_start_gadget: bool = False

    def stop(self, unit: str) -> None:
        self.calls.append(f"stop {unit}")

    def start(self, unit: str) -> None:
        self.calls.append(f"start {unit}")
        if unit == GADGET and self.fail_start_gadget:
            raise RuntimeError("gadget failed")


@dataclass
class FakeNotifier:
    sent: list[Notification] = field(default_factory=list)
    channel: str = "fake"

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


def _name(when: datetime, camera: str, seq: int) -> str:
    return f"blink/{when:%y-%m}/{when:%y-%m-%d}/{when:%H-%M-%S}_{camera}_{seq:03d}.mp4"


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        config = load_config(ROOT / "config.example.yaml")
        self.config: AppConfig = config.model_copy(
            update={
                "paths": config.paths.model_copy(
                    update={"data_dir": tmp_path / "data", "image": tmp_path / "usb.img"}
                )
            }
        )
        self.volume = tmp_path / "volume"
        self.db = Database(self.config.paths.db_path)
        self.systemd = FakeSystemd()
        self.notifier = FakeNotifier()
        self.bound = False
        self.fsck = (True, "clean")
        self.rw_mounts = 0
        self.now = NOW

    def add(self, age_days: float, archived: bool = True, seq: int = 1) -> str:
        rel = _name(self.now - timedelta(days=age_days), "Deck", seq)
        path = self.volume / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 1000)
        seen = self.now - timedelta(days=age_days)
        self.db.ledger_observe(rel, 1000, path.stat().st_mtime, seen)
        if archived:
            copy = self.config.paths.archive_dir / rel
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b"x" * 1000)
            self.db.add_clip(
                camera="Deck",
                recorded_at_utc=seen,
                duration_s=4,
                rel_path=rel,
                archive_path=copy,
                size_bytes=1000,
                sha256="x",
                source="gadget",
                now=seen,
            )
        return rel

    @contextmanager
    def _ro(self, image: Path) -> Iterator[Path]:
        yield self.volume

    @contextmanager
    def _rw(self, image: Path) -> Iterator[Path]:
        assert not self.bound and "stop " + GADGET in self.systemd.calls
        self.rw_mounts += 1
        yield self.volume

    @contextmanager
    def _lock(self, image: Path, wait_s: float) -> Iterator[bool]:
        yield True

    def cleanup(self) -> Cleanup:
        return Cleanup(
            self.config,
            self.db,
            self.systemd,
            [self.notifier],
            now=lambda: self.now,
            sleep=lambda s: None,
            mount_ro=self._ro,
            mount_rw=self._rw,
            lock=self._lock,
            fsck=lambda image: self.fsck,
            is_bound=lambda: self.bound,
        )


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def test_deletes_only_old_archived_clips(h: Harness) -> None:
    old = h.add(40, seq=1)
    unarchived = h.add(45, archived=False, seq=2)
    recent = h.add(10, seq=3)
    result = h.cleanup().run()
    assert result.status == "done" and result.deleted == 1 and result.kept == 1
    assert not (h.volume / old).exists()
    assert (h.volume / unarchived).exists() and (h.volume / recent).exists()
    assert h.systemd.calls == [
        f"stop {WATCHDOG}",
        f"stop {GADGET}",
        f"start {GADGET}",
        f"start {WATCHDOG}",
    ]
    assert h.notifier.sent == []  # success is silent
    saved = json.loads(h.db.get_setting("cleanup_last") or "{}")
    assert saved["status"] == "done" and saved["deleted"] == 1


def test_dry_run_changes_nothing(h: Harness) -> None:
    old = h.add(40)
    result = h.cleanup().run(dry_run=True)
    assert result.status == "dry-run" and result.files == [old]
    assert (h.volume / old).exists() and h.systemd.calls == [] and h.rw_mounts == 0
    assert h.db.get_setting("cleanup_last") is None


def test_nothing_to_do_keeps_the_gadget_up(h: Harness) -> None:
    h.add(5)
    assert h.cleanup().run().status == "nothing"
    assert h.systemd.calls == []


def test_waits_for_quiet_then_skips(h: Harness) -> None:
    h.add(40)
    h.db.ledger_observe("blink/new.mp4", 1, 1.0, h.now - timedelta(minutes=1))
    result = h.cleanup().run()
    assert result.status == "skipped" and h.systemd.calls == []


def test_gadget_still_bound_aborts_and_restores(h: Harness) -> None:
    old = h.add(40)
    h.bound = True
    result = h.cleanup().run()
    assert result.status == "failed" and "still bound" in result.message
    assert (h.volume / old).exists() and h.rw_mounts == 0
    assert h.systemd.calls[-2:] == [f"start {GADGET}", f"start {WATCHDOG}"]
    assert h.notifier.sent[0].title == "Pulizia della chiavetta non riuscita"


def test_fsck_errors_alert(h: Harness) -> None:
    h.add(40)
    h.fsck = (False, "found 1 error")
    result = h.cleanup().run()
    assert result.status == "done" and result.fsck_ok is False
    assert h.notifier.sent[0].title == "Pulizia: errori sulla chiavetta"


def test_watchdog_restarted_even_if_gadget_fails(h: Harness) -> None:
    h.add(40)
    h.systemd.fail_start_gadget = True
    result = h.cleanup().run()
    assert result.status == "failed"
    assert h.systemd.calls[-1] == f"start {WATCHDOG}"


def test_clip_without_a_real_archive_copy_is_kept(h: Harness) -> None:
    old = h.add(40)
    (h.config.paths.archive_dir / old).unlink()  # the DB says archived, the file is gone
    result = h.cleanup().run()
    assert result.status == "nothing" and result.kept == 1 and (h.volume / old).exists()
