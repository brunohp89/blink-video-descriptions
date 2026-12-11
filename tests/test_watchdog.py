from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from blink_describer.config import AppConfig, WebConfig, load_config
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import Database, PushSubscription
from blink_describer.watchdog import (
    UNITS,
    UnitStatus,
    Watchdog,
    WatchdogState,
    mount_unit,
    nothing_to_do,
)

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 8, 20, 15, 30, tzinfo=UTC)  # 15:15 local
MOUNT = "mnt-ssd.mount"


@dataclass
class FakeSystemd:
    down: set[str] = field(default_factory=set)
    since: datetime = T0
    start_works: bool = True
    starts: int = 0

    def status(self, unit: str) -> UnitStatus:
        if unit in self.down:
            return UnitStatus(unit, "inactive", self.since)
        return UnitStatus(unit, "active", None)

    def start(self, units: Sequence[str]) -> bool:
        self.starts += 1
        if self.start_works:
            self.down.clear()
        return self.start_works


@dataclass
class FakeNotifier:
    sent: list[Notification]
    fail: bool = False
    channel: str = "fake"

    def send(self, notification: Notification) -> None:
        if self.fail:
            raise NotifyError("offline")
        self.sent.append(notification)


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        config = load_config(ROOT / "config.example.yaml")
        self.config: AppConfig = config.model_copy(
            update={
                "paths": config.paths.model_copy(update={"data_dir": tmp_path / "data"}),
                "web": WebConfig(base_url="https://blink.test"),
            }
        )
        self.state = tmp_path / "state" / "state.json"
        self.systemd = FakeSystemd()
        self.sent: list[Notification] = []
        self.fail = False
        self.sleeps: list[float] = []
        self.now = T0 + timedelta(minutes=2)

    def notifiers(self, subs: Sequence[PushSubscription]) -> Sequence[Notifier]:
        return [FakeNotifier(self.sent, fail=self.fail)]

    def run(self) -> str:
        dog = Watchdog(
            self.config,
            self.systemd,
            self.state,
            self.notifiers,
            now=lambda: self.now,
            mount=MOUNT,
            sleep=self.sleeps.append,
        )
        return dog.run_once()


def test_mount_unit_name() -> None:
    assert mount_unit(Path("/mnt/ssd")) == MOUNT


def test_all_running_caches_subscriptions(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    db = Database(h.config.paths.db_path)
    db.add_push_subscription(PushSubscription("https://push/a", "k", "a"), None, T0)
    db.add_push_subscription(PushSubscription("https://push/clips-only", "k", "a"), None, T0)
    db.set_push_system("https://push/a", True)
    db.close()
    assert h.run() == "ok"
    assert h.sent == [] and h.systemd.starts == 0
    # Only the phones that turned system alerts on.
    cached = WatchdogState.load(h.state).subscriptions
    assert [s["endpoint"] for s in cached] == ["https://push/a"]


def test_restart_then_restored_notification(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.systemd.down = {*UNITS, MOUNT}
    assert h.run() == "restored"
    [message] = h.sent
    assert message.title == "Sistema ripristinato"
    assert "dalle 15:15 per circa 2 min (disco SSD scollegato)" in message.message
    assert message.click_url == "https://blink.test/diagnostica"
    assert h.run() == "ok" and len(h.sent) == 1  # reported once


def test_down_alert_once_then_restored_with_full_duration(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    # A database must never be created while the SSD is gone.
    h.systemd.down = {UNITS[0], MOUNT}
    h.systemd.start_works = False
    assert h.run() == "down"
    h.now += timedelta(minutes=2)
    assert h.run() == "down"
    [alert] = h.sent
    assert alert.title == "Sistema fermo: serve un intervento"
    assert "porta USB blu" in alert.message and "alimentazione" in alert.message
    assert alert.priority == 5 and alert.click_url is None
    assert sum(h.sleeps) >= 25  # waited for the restart before alerting
    assert not h.config.paths.db_path.exists()

    h.systemd.start_works = True
    h.now += timedelta(minutes=6)  # 10 min after the stop
    assert h.run() == "restored"
    assert "per circa 10 min" in h.sent[-1].message


def test_failed_notification_is_retried(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.systemd.down = {UNITS[2]}
    h.fail = True
    assert h.run() == "restored" and h.sent == []
    h.fail = False
    h.now += timedelta(minutes=2)
    assert h.run() == "restored"
    [message] = h.sent
    assert "per circa 2 min" in message.message  # recovery time kept from the first run
    assert "SSD" not in message.message


def test_systemctl_status_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from blink_describer.watchdog import Systemctl

    outputs = {
        "a.service": "ActiveState=inactive\nInactiveEnterTimestamp=@1796760930\n",
        "b.service": "ActiveState=active\nInactiveEnterTimestamp=\n",
    }

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=outputs[cmd[-1]], stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    down = Systemctl().status("a.service")
    assert down.down and down.inactive_since == datetime.fromtimestamp(1796760930, UTC)
    up = Systemctl().status("b.service")
    assert not up.down and up.inactive_since is None


def test_fast_path_skips_only_when_all_is_well(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    Database(h.config.paths.db_path).close()
    assert not nothing_to_do(h.systemd, h.state, h.now)  # no subscription copy yet
    assert h.run() == "ok"
    assert nothing_to_do(h.systemd, h.state, h.now)
    assert not nothing_to_do(h.systemd, h.state, h.now + timedelta(minutes=11))
    h.systemd.down = {UNITS[1]}
    assert not nothing_to_do(h.systemd, h.state, h.now)


def test_restart_without_ssd_issue_has_reboot_instructions(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.systemd.down = {UNITS[1]}
    h.systemd.start_works = False
    assert h.run() == "down"
    assert "sudo reboot" in h.sent[0].message and "SSD" not in h.sent[0].message


def test_broken_config_is_reported_to_healthchecks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.request

    from blink_describer import watchdog

    broken = tmp_path / "config.yaml"
    broken.write_text("timezone: America/New_York\n  sudo nano /opt/blink-describer/c\nx: 1\n")
    sent: list[tuple[str, bytes]] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b"OK"

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> Response:
        sent.append((request.full_url, request.data or b""))
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("HEALTHCHECK_URL", "https://hc-ping.com/abc")
    monkeypatch.setattr(watchdog, "nothing_to_do", lambda *args: False)
    state = tmp_path / "state.json"
    args = ["--config", str(broken), "--env-file", str(tmp_path / "none"), "--state", str(state)]

    assert watchdog.main(args) == 2
    assert sent[0][0] == "https://hc-ping.com/abc/fail"
    assert b"config.yaml non valido" in sent[0][1] and b"blinkctl check" in sent[0][1]
    assert watchdog.main(args) == 2 and len(sent) == 1  # at most every 5 minutes
