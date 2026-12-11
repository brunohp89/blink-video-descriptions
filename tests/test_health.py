from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.config import load_config
from blink_describer.health import HealthMonitor, current_problems
from blink_describer.notifiers.base import Notification
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)


@dataclass
class FakeNotifier:
    sent: list[Notification] = field(default_factory=list)
    channel: str = "webpush"

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


def test_silent_failures_alert_once_and_clear(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    notifier = FakeNotifier()
    clock = [T0]
    watchdog_on = [True]
    monitor = HealthMonitor(
        load_config(ROOT / "config.example.yaml"), db, [notifier],
        now=lambda: clock[0], is_active=lambda unit: watchdog_on[0], started_at=T0,
    )  # fmt: skip

    def tick(minutes: int) -> list[str]:
        clock[0] += timedelta(minutes=minutes)
        db.set_setting("ingest_ok_at", clock[0].isoformat())
        monitor.check()
        return [n.title for n in notifier.sent]

    # A clip seen, its describe job failing for more than 30 minutes, nothing described.
    db.ledger_observe("blink/a.mp4", 1, 1.0, T0)
    clip_id = db.add_clip(
        camera="Deck", recorded_at_utc=T0, duration_s=4, rel_path="blink/a.mp4",
        archive_path=tmp_path / "a.mp4", size_bytes=1, sha256="x", source="t", now=T0,
    )  # fmt: skip
    db.enqueue(clip_id, "describe", T0)
    job = db.claim_job(T0)
    assert job is not None
    db.fail_job(job.id, "provider error: ClientError 403: API key revoked", T0, T0)
    assert tick(10) == []  # not yet 30 minutes
    assert tick(25) == ["Problema: analisi AI ferma"]
    assert "403" in notifier.sent[0].message
    assert tick(10) == ["Problema: analisi AI ferma"]  # once only
    assert "ai" in current_problems(db)

    db.complete_job(job.id, clock[0])  # fixed
    assert tick(10)[-1] == "Risolto: analisi AI ferma" and current_problems(db) == {}

    watchdog_on[0] = False  # watchdog timer stopped: alert only after an hour
    assert tick(30)[-1] == "Risolto: analisi AI ferma"
    assert tick(65)[-1] == "Problema: watchdog fermo"

    clock[0] += timedelta(hours=25)  # no new clip for 25 h and the drive not read
    monitor.check()
    titles = [n.title for n in notifier.sent]
    assert "Problema: nessuna clip nuova" in titles
    assert "Problema: chiavetta non letta" in titles


def test_watchdog_heartbeat(tmp_path: Path, monkeypatch: object) -> None:
    import urllib.request

    import pytest

    from blink_describer.watchdog import Watchdog
    from tests.test_watchdog import MOUNT, FakeSystemd

    mp = pytest.MonkeyPatch()
    pings: list[tuple[str, bytes]] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b"OK"

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> Response:
        pings.append((request.full_url, request.data or b""))
        return Response()

    mp.setattr(urllib.request, "urlopen", fake_urlopen)
    mp.setenv("HEALTHCHECK_URL", "https://hc-ping.com/abc")
    from blink_describer import watchdog

    mp.setattr(watchdog, "pi_line", lambda: "Pi 54 °C · alimentazione ok")
    try:
        config = load_config(ROOT / "config.example.yaml")
        config = config.model_copy(
            update={"paths": config.paths.model_copy(update={"data_dir": tmp_path / "data"})}
        )
        db = Database(config.paths.db_path)
        clock = [T0]
        systemd = FakeSystemd()

        def run() -> str:
            dog = Watchdog(config, systemd, tmp_path / "state.json", lambda subs: [],
                           now=lambda: clock[0], mount=MOUNT, sleep=lambda s: None)  # fmt: skip
            return dog.run_once()

        ok = "OK · Pi 54 °C · alimentazione ok".encode()
        assert run() == "ok" and pings == [("https://hc-ping.com/abc", ok)]
        clock[0] += timedelta(minutes=1)
        run()
        assert len(pings) == 1  # every 5 minutes only
        db.set_setting("health_problems", '{"ai": {"text": "Analisi AI ferma"}}')
        clock[0] += timedelta(minutes=5)
        run()
        fail = "Analisi AI ferma\nPi 54 °C · alimentazione ok".encode()
        assert pings[-1] == ("https://hc-ping.com/abc/fail", fail)
    finally:
        mp.undo()
