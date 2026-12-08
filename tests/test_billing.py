from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from blink_describer.billing import BalanceMonitor, estimate_balance, is_credit_exhausted
from blink_describer.config import AppConfig, WebConfig, load_config
from blink_describer.notifiers.base import Notification, NotifyError
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


@dataclass
class FakeNotifier:
    channel: str = "fake"
    sent: list[Notification] = field(default_factory=list)
    fail: bool = False

    def send(self, notification: Notification) -> None:
        if self.fail:
            raise NotifyError("down")
        self.sent.append(notification)


def _config() -> AppConfig:
    config = load_config(ROOT / "config.example.yaml")
    return config.model_copy(update={"web": WebConfig(base_url="https://blink.test/")})


def _spend(db: Database, cost: float, at: datetime) -> None:
    rel = f"blink/{at.timestamp()}.mp4"
    db.ledger_observe(rel, 1, 1.0, at)
    clip_id = db.add_clip(
        camera="Deck",
        recorded_at_utc=at,
        duration_s=4.0,
        rel_path=rel,
        archive_path=Path(f"/archive/{at.timestamp()}.mp4"),
        size_bytes=1,
        sha256="x",
        source="t",
        now=at,
    )
    db.add_description(
        clip_id=clip_id,
        backend="lite",
        provider="gemini",
        model="m",
        summary="s",
        description=None,
        raw_text=None,
        chain_path="lite:found",
        throttled=False,
        latency_ms=1,
        cost_usd=cost,
        notify=False,
        notify_reasons=(),
        now=at,
    )


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "db.sqlite")


def test_estimate_subtracts_spend_since_entry(db: Database) -> None:
    assert estimate_balance(db) is None
    _spend(db, 0.5, T0 - timedelta(hours=1))  # before the entry: not counted
    db.add_balance(5.0, T0)
    _spend(db, 0.25, T0 + timedelta(hours=1))
    _spend(db, 0.25, T0 + timedelta(hours=2))
    estimate = estimate_balance(db)
    assert estimate is not None
    assert estimate.spent_since_usd == pytest.approx(0.5)
    assert estimate.remaining_usd == pytest.approx(4.5)


def test_credit_exhausted_detection() -> None:
    assert is_credit_exhausted("provider error: ClientError 402: Payment Required")
    assert is_credit_exhausted("Your prepayment credits are depleted.")
    assert not is_credit_exhausted("provider error: ClientError 429: quota")
    assert not is_credit_exhausted("invalid output: 4020 tokens")
    assert not is_credit_exhausted(None)


def test_low_balance_alert_once_per_entry(db: Database) -> None:
    notifier = FakeNotifier()
    monitor = BalanceMonitor(_config(), db, [notifier])
    db.add_balance(1.2, T0)
    monitor.check((), T0)
    assert notifier.sent == []  # still above $1

    _spend(db, 0.3, T0 + timedelta(minutes=5))
    monitor.check((), T0 + timedelta(minutes=5))
    monitor.check((), T0 + timedelta(minutes=6))
    [alert] = notifier.sent
    assert alert.title == "Credito Gemini quasi finito"
    assert "$0.90" in alert.message
    assert alert.click_url == "https://blink.test/diagnostica"

    db.add_balance(0.5, T0 + timedelta(minutes=10))  # a new entry re-arms the alert
    monitor.check((), T0 + timedelta(minutes=10))
    assert len(notifier.sent) == 2


def test_failed_alert_is_retried(db: Database) -> None:
    notifier = FakeNotifier(fail=True)
    monitor = BalanceMonitor(_config(), db, [notifier])
    db.add_balance(0.5, T0)
    monitor.check((), T0)
    notifier.fail = False
    monitor.check((), T0)
    assert len(notifier.sent) == 1


def test_exhausted_alert_at_most_daily(db: Database) -> None:
    notifier = FakeNotifier()
    monitor = BalanceMonitor(_config(), db, [notifier])
    error = ("provider error: ClientError 402: Payment Required",)
    monitor.check(error, T0)
    monitor.check(error, T0 + timedelta(hours=3))
    assert [n.title for n in notifier.sent] == ["Credito Gemini esaurito"]
    monitor.check(error, T0 + timedelta(days=1, minutes=1))
    assert len(notifier.sent) == 2
