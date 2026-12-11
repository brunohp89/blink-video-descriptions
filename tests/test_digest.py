from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from blink_describer.config import WebConfig, load_config
from blink_describer.digest import DigestSender
from blink_describer.notifiers.base import Notification
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
MORNING = datetime(2026, 12, 9, 14, 0, tzinfo=UTC)  # 09:00 New York


@dataclass
class FakeNotifier:
    sent: list[Notification] = field(default_factory=list)
    channel: str = "webpush"

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


def _clip(db: Database, n: int, at: datetime, desc: dict[str, Any] | None, notify: bool) -> None:
    rel = f"blink/{n}.mp4"
    db.ledger_observe(rel, 1, 1.0, at)
    clip_id = db.add_clip(
        camera="Deck", recorded_at_utc=at, duration_s=4, rel_path=rel,
        archive_path=Path(f"/a/{n}.mp4"), size_bytes=1, sha256="x", source="t", now=at,
    )  # fmt: skip
    db.add_description(
        clip_id=clip_id, backend="b", provider="gemini", model="m",
        summary=desc["summary"] if desc else None, description=desc, raw_text=None,
        chain_path="b:found" if desc else "paused", throttled=False, latency_ms=1,
        cost_usd=0.01 if desc else 0.0, notify=notify, notify_reasons=(), now=at,
    )  # fmt: skip


def _desc(**facts: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "summary": "s", "people_count": 0, "people_indoor_visible": 0, "animals": [],
        "vehicles": [], "package": False, "unusual": False,
    }  # fmt: skip
    base.update(facts)
    return base


def test_digest_once_in_the_evening(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    config = load_config(ROOT / "config.example.yaml").model_copy(
        update={"web": WebConfig(base_url="https://blink.test")}
    )
    _clip(db, 1, MORNING, _desc(people_count=1, package=True), notify=True)
    _clip(db, 2, MORNING + timedelta(hours=1), _desc(animals=["squirrel", "squirrel"]), False)
    _clip(db, 3, MORNING + timedelta(hours=2), _desc(animals=["squirrel", "fox"]), True)
    _clip(db, 4, MORNING + timedelta(hours=3), None, False)  # paused
    _clip(db, 5, MORNING - timedelta(days=1), _desc(people_count=1), True)  # yesterday

    notifier = FakeNotifier()
    clock = [MORNING + timedelta(hours=11)]  # 20:00 local: too early
    sender = DigestSender(config, db, [notifier], now=lambda: clock[0])
    assert not sender.check()
    clock[0] = MORNING + timedelta(hours=12, minutes=31)  # 21:31
    assert sender.check()
    assert not sender.check()  # once a day
    [digest, clips_only] = notifier.sent
    assert digest.title == "Riepilogo di oggi (09/12)"
    clips = (
        "4 clip, 2 notificate. Persone fuori in 1, pacchi 1. "
        "Animali: 2 scoiattoli, 1 volpe. Non analizzate: 1. Spesa AI $0.03."
    )
    assert digest.message == clips + " ✅ Sistema OK."
    assert digest.click_url == "https://blink.test/?day=2026-12-09" and digest.tag == "digest"
    # For the phones without system alerts: the same, without the system line.
    assert (clips_only.message, clips_only.category) == (clips, "digest-clips")
    assert clips_only.title == digest.title and clips_only.tag == "digest"

    clock[0] += timedelta(days=1)  # next evening, no clips
    assert sender.check()
    assert notifier.sent[-2].message.startswith("Giornata tranquilla: nessuna clip registrata.")


def test_digest_status_lists_outages_and_problems(tmp_path: Path) -> None:
    import json

    from blink_describer.digest import status_line

    db = Database(tmp_path / "db.sqlite")
    assert status_line(db, "2026-12-09") == "✅ Sistema OK."
    db.set_setting("outages:2026-12-09", "2")
    db.set_setting("health_problems", json.dumps({"no_clips": {"text": "Nessuna clip nuova"}}))
    assert status_line(db, "2026-12-09") == (
        "⚠️ Da controllare: 2 interruzioni (ripristinate); Nessuna clip nuova"
    )
