from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.config import load_config
from blink_describer.notifiers.base import Notification
from blink_describer.reboot import SETTING, Rebooter
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 13, 10, 10, tzinfo=UTC)  # 05:10 New York


@dataclass
class FakeNotifier:
    sent: list[Notification] = field(default_factory=list)
    channel: str = "webpush"

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


def _rebooter(tmp_path: Path, busy: set[str] | None = None, last_clip: datetime | None = None):  # type: ignore[no-untyped-def]
    config = load_config(ROOT / "config.example.yaml")
    db = Database(tmp_path / "db.sqlite")
    if last_clip is not None:
        db.ledger_observe("blink/a.mp4", 1, 1.0, last_clip)
    notifier = FakeNotifier()
    reboots: list[str] = []
    clock = [NOW]

    def sleep(seconds: float) -> None:
        clock[0] += timedelta(seconds=seconds)

    rebooter = Rebooter(
        config, db, [notifier], is_active=lambda unit: unit in (busy or set()),
        reboot=lambda: reboots.append("reboot"), now=lambda: clock[0], sleep=sleep,
        required=tmp_path / "reboot-required", packages=tmp_path / "reboot-required.pkgs",
    )  # fmt: skip
    return rebooter, db, notifier, reboots


def test_nothing_to_do_without_the_flag(tmp_path: Path) -> None:
    rebooter, _, notifier, reboots = _rebooter(tmp_path)
    assert rebooter.run() == "not-needed" and reboots == [] and notifier.sent == []


def test_reboots_with_notice_when_required_and_quiet(tmp_path: Path) -> None:
    rebooter, db, notifier, reboots = _rebooter(tmp_path, last_clip=NOW - timedelta(hours=1))
    (tmp_path / "reboot-required").write_text("*** System restart required ***\n")
    (tmp_path / "reboot-required.pkgs").write_text(
        "linux-image-rpi-v8\nlinux-image-rpi-v8\nraspi-firmware\nlibc6\nopenssl\nsystemd\n"
    )
    assert rebooter.run(dry_run=True) == "dry-run" and reboots == []
    assert rebooter.run() == "rebooting" and reboots == ["reboot"]
    message = notifier.sent[0].message
    assert notifier.sent[0].title == "Riavvio del Raspberry Pi"
    assert "libc6, linux-image-rpi-v8, openssl, raspi-firmware e altri 1" in message
    assert json.loads(db.get_setting(SETTING) or "{}")["packages"][0] == "libc6"


def test_waits_for_backup_and_for_a_quiet_moment(tmp_path: Path) -> None:
    (tmp_path / "reboot-required").write_text("")
    rebooter, _, _, reboots = _rebooter(tmp_path, busy={"blink-backup.service"})
    assert rebooter.run() == "busy" and reboots == []
    for updating in ("blink-full-upgrade.service", "apt-daily-upgrade.service"):
        rebooter, _, _, reboots = _rebooter(tmp_path, busy={updating})
        assert rebooter.run() == "busy" and reboots == []  # never halfway through apt

    # A clip seen just now, and more keep coming: no quiet moment within 20 minutes.
    rebooter, db, _, reboots = _rebooter(tmp_path / "b", last_clip=NOW)
    (tmp_path / "b" / "reboot-required").write_text("")
    original = rebooter._sleep
    count = [0]

    def busy_sleep(seconds: float) -> None:
        original(seconds)
        count[0] += 1
        db.ledger_observe(f"blink/new-{count[0]}.mp4", 1, 1.0, rebooter._now())

    rebooter._sleep = busy_sleep
    assert rebooter.run() == "skipped" and reboots == []
