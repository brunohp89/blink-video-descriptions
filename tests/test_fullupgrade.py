from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from blink_describer.config import load_config
from blink_describer.fullupgrade import SETTING, FullUpgrade, Result, parse_simulation
from blink_describer.notifiers.base import Notification
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2027, 1, 3, 9, 30, tzinfo=UTC)

SIMULATION = """Reading package lists...
Calculating upgrade...
The following packages will be upgraded:
  cloudflared linux-image-rpi-v8
Inst cloudflared [2025.11.1] (2025.12.0 cloudflare:any [arm64])
Inst linux-image-6.18.70+rpt-rpi-v8 (1:6.18.70-1+rpt1 Raspberry Pi:trixie [arm64])
Remv old-thing [1.0]
Conf cloudflared (2025.12.0 cloudflare:any [arm64])
"""


@dataclass
class FakeNotifier:
    channel: str = "fake"
    sent: list[Notification] = field(default_factory=list)

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


@dataclass
class FakeApt:
    simulation: str = SIMULATION
    fail: str | None = None  # the apt command that fails
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, args: list[str]) -> Result:
        self.calls.append(args)
        if self.fail and self.fail in args:
            return Result(False, "E: Could not get lock\nE: Unable to acquire the dpkg lock")
        return Result(True, self.simulation if "-s" in args else "")


def _upgrade(tmp_path: Path, apt: FakeApt, reboot: bool = False):  # type: ignore[no-untyped-def]
    db = Database(tmp_path / "db.sqlite")
    notifier = FakeNotifier()
    flag = tmp_path / "reboot-required"
    if reboot:
        flag.write_text("")
    runner = FullUpgrade(
        load_config(ROOT / "config.example.yaml"), db, [notifier], apt=apt, now=lambda: NOW,
        reboot_required=flag,
    )  # fmt: skip
    return runner, db, notifier


def test_parse_simulation() -> None:
    plan = parse_simulation(SIMULATION)
    assert plan.install == ["cloudflared", "linux-image-6.18.70+rpt-rpi-v8"]
    assert plan.remove == ["old-thing"]


def test_upgrade_then_reboot_tonight(tmp_path: Path) -> None:
    apt = FakeApt()
    runner, db, notifier = _upgrade(tmp_path, apt, reboot=True)
    assert runner.run() == "upgraded"
    assert apt.calls == [["update"], ["-s", "full-upgrade"], ["-y", "full-upgrade"]]
    [sent] = notifier.sent
    assert sent.title == "Aggiornamento mensile" and sent.category == "system"
    assert "2 pacchetti aggiornati: cloudflared, linux-image" in sent.message
    assert "Rimossi: old-thing." in sent.message and "alle 05:10" in sent.message
    stored = json.loads(db.get_setting(SETTING) or "{}")
    assert stored["ok"] and stored["installed"][0] == "cloudflared" and stored["error"] is None


def test_nothing_to_do_is_silent(tmp_path: Path) -> None:
    apt = FakeApt(simulation="Reading package lists...\n0 upgraded, 0 newly installed.\n")
    runner, db, notifier = _upgrade(tmp_path, apt)
    assert runner.run() == "nothing"
    assert notifier.sent == [] and ["-y", "full-upgrade"] not in apt.calls
    assert json.loads(db.get_setting(SETTING) or "{}")["ok"] is True


def test_dry_run_installs_nothing(tmp_path: Path) -> None:
    apt = FakeApt()
    runner, db, notifier = _upgrade(tmp_path, apt)
    assert runner.run(dry_run=True) == "dry-run"
    assert ["-y", "full-upgrade"] not in apt.calls
    assert notifier.sent == [] and db.get_setting(SETTING) is None


def test_failure_alerts(tmp_path: Path) -> None:
    runner, db, notifier = _upgrade(tmp_path, FakeApt(fail="-y"))
    assert runner.run() == "failed"
    [sent] = notifier.sent
    assert sent.title == "Aggiornamento mensile non riuscito" and sent.priority == 4
    assert "installazione" in sent.message and "dpkg lock" in sent.message
    stored = json.loads(db.get_setting(SETTING) or "{}")
    assert stored["ok"] is False and stored["installed"] == []
