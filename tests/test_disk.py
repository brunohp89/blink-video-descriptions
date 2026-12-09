from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.config import load_config
from blink_describer.disk import DiskMonitor, Usage, image_usage
from blink_describer.notifiers.base import Notification
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


@dataclass
class FakeNotifier:
    sent: list[Notification] = field(default_factory=list)
    channel: str = "fake"

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


def test_alerts_once_and_rearm(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    notifier = FakeNotifier()
    ssd = [Usage(used=90, total=100)]
    monitor = DiskMonitor(
        load_config(ROOT / "config.example.yaml"), db, [notifier], ssd=lambda: ssd[0]
    )
    monitor.check(T0)
    monitor.check(T0 + timedelta(minutes=5))  # throttled
    monitor.check(T0 + timedelta(minutes=20))  # still full: no second alert
    assert [n.title for n in notifier.sent] == ["Disco SSD quasi pieno"]
    assert "90%" in notifier.sent[0].message

    ssd[0] = Usage(used=70, total=100)  # cleaned up: re-armed
    monitor.check(T0 + timedelta(minutes=40))
    ssd[0] = Usage(used=95, total=100)
    monitor.check(T0 + timedelta(minutes=60))
    assert len(notifier.sent) == 2

    db.set_setting("image_usage", json.dumps({"used": 95, "total": 100, "at": T0.isoformat()}))
    monitor.check(T0 + timedelta(minutes=80))
    assert notifier.sent[-1].title == "Chiavetta del Sync Module quasi piena"
    usage = image_usage(db)
    assert usage is not None and round(usage.percent) == 95 and usage.at == T0
