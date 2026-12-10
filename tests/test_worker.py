from __future__ import annotations

import shutil
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from blink_describer.config import AppConfig, ThrottleConfig, WorkerConfig, load_config
from blink_describer.describers.base import DescribeRequest, DescribeResult
from blink_describer.describers.chain import DescriberChain
from blink_describer.notifiers.base import Notification, NotifyError
from blink_describer.processor.worker import Worker
from blink_describer.storage import Database
from tests.conftest import VALID_JSON
from tests.test_chain import QUIET, FakeDescriber

ROOT = Path(__file__).resolve().parents[1]
RECORDED = datetime(2026, 12, 8, 1, 27, 6, tzinfo=UTC)  # 20:27 local


@dataclass
class FakeNotifier:
    channel: str = "fake"
    sent: list[Notification] = field(default_factory=list)
    fail: bool = False

    def send(self, notification: Notification) -> None:
        if self.fail:
            raise NotifyError("down")
        self.sent.append(notification)


_DATA: list[Path] = []


@pytest.fixture(autouse=True)
def _data_dir(tmp_path: Path) -> None:
    """Each test's archive lives under its tmp_path (the worker refuses other paths)."""
    _DATA[:] = [tmp_path / "data"]


def _config(**updates: object) -> AppConfig:
    config = load_config(ROOT / "config.example.yaml")
    paths = config.paths.model_copy(update={"data_dir": _DATA[0]})
    return config.model_copy(update={"paths": paths, **updates})


def _add_clip(db: Database, tmp_path: Path, clip: Path, recorded: datetime, n: int = 1) -> int:
    target = tmp_path / "data" / "clips" / f"clip{n}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(clip, target)
    rel = f"blink/{n}.mp4"
    db.ledger_observe(rel, 1, 1.0, recorded)
    clip_id = db.add_clip(
        camera="Garage",
        recorded_at_utc=recorded,
        duration_s=4.0,
        rel_path=rel,
        archive_path=target,
        size_bytes=target.stat().st_size,
        sha256="x",
        source="test",
        now=recorded,
    )
    db.enqueue(clip_id, "describe", recorded)
    return clip_id


def _worker(
    config: AppConfig,
    db: Database,
    describers: list[FakeDescriber],
    notifier: FakeNotifier,
    now: datetime,
) -> Worker:
    chain = DescriberChain(describers, policy=config.notifications)
    return Worker(config, db, chain, [notifier], now=lambda: now)


def test_describe_then_notify(tmp_path: Path, synthetic_clip: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    clip_id = _add_clip(db, tmp_path, synthetic_clip, RECORDED)
    notifier = FakeNotifier()
    lite = FakeDescriber("lite", VALID_JSON, cost=0.0004)
    worker = _worker(_config(), db, [lite], notifier, RECORDED + timedelta(seconds=25))

    assert worker.run_once()  # describe
    clip = db.get_clip(clip_id)
    assert clip.thumb_path is not None and clip.thumb_path.exists()
    record = db.latest_description(clip_id)
    assert record is not None and record.notify and "people_outside" in record.notify_reasons
    assert db.job_status(clip_id, "notify") == "pending"

    assert worker.run_once()  # notify
    [sent] = notifier.sent
    assert sent.title == "Garage 20:27"
    assert sent.message == "Un corriere lascia un pacco davanti alla porta."
    assert sent.attachment == clip.thumb_path
    assert "package" in sent.tags
    assert db.job_status(clip_id, "notify") == "done"
    assert not worker.run_once()


def test_throttled_clip_skips_cloud(tmp_path: Path, synthetic_clip: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    config = _config(throttle=ThrottleConfig(window_s=600, max_clips=1))
    first = _add_clip(db, tmp_path, synthetic_clip, RECORDED, n=1)
    second = _add_clip(db, tmp_path, synthetic_clip, RECORDED + timedelta(seconds=30), n=2)
    local = FakeDescriber("local", QUIET, local=True)
    lite = FakeDescriber("lite", VALID_JSON)
    worker = _worker(config, db, [local, lite], FakeNotifier(), RECORDED + timedelta(minutes=1))
    worker.run_once()  # first clip: local quiet -> escalates to lite
    assert len(lite.calls) == 1
    worker.run_once()  # notify job of the first clip
    worker.run_once()  # second clip: throttled, local only
    assert len(lite.calls) == 1 and len(local.calls) == 2
    record = db.latest_description(second)
    assert record is not None and record.throttled and not record.notify
    assert db.latest_description(first) is not None


def test_failures_back_off_then_die(tmp_path: Path, synthetic_clip: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    clip_id = _add_clip(db, tmp_path, synthetic_clip, RECORDED)
    config = _config(worker=WorkerConfig(max_attempts=2, backoff_base_s=60))
    now = RECORDED + timedelta(seconds=30)
    broken = FakeDescriber("lite", None)
    worker = _worker(config, db, [broken], FakeNotifier(), now)
    worker.run_once()
    assert db.job_status(clip_id, "describe") == "pending"
    assert not worker.run_once()  # backoff: not due yet
    later = _worker(config, db, [broken], FakeNotifier(), now + timedelta(seconds=61))
    later.run_once()
    assert db.job_status(clip_id, "describe") == "dead"


def test_old_clip_does_not_notify_and_failed_push_retries(
    tmp_path: Path, synthetic_clip: Path
) -> None:
    db = Database(tmp_path / "db.sqlite")
    old = _add_clip(db, tmp_path, synthetic_clip, RECORDED)
    worker = _worker(
        _config(),
        db,
        [FakeDescriber("lite", VALID_JSON)],
        FakeNotifier(),
        RECORDED + timedelta(hours=2),
    )
    worker.run_once()
    record = db.latest_description(old)
    assert record is not None and not record.notify
    assert db.job_status(old, "notify") is None

    fresh = _add_clip(db, tmp_path, synthetic_clip, RECORDED + timedelta(hours=2), n=2)
    down = FakeNotifier(fail=True)
    worker = _worker(
        _config(),
        db,
        [FakeDescriber("lite", VALID_JSON)],
        down,
        RECORDED + timedelta(hours=2, seconds=20),
    )
    worker.run_once()
    worker.run_once()
    assert db.job_status(fresh, "notify") == "pending"  # rescheduled, not lost


@pytest.mark.parametrize("applies_to", ["all"])
def test_throttle_all_stores_without_description(
    tmp_path: Path, synthetic_clip: Path, applies_to: str
) -> None:
    db = Database(tmp_path / "db.sqlite")
    config = _config(throttle=ThrottleConfig(max_clips=1, applies_to=applies_to))
    _add_clip(db, tmp_path, synthetic_clip, RECORDED, n=1)
    second = _add_clip(db, tmp_path, synthetic_clip, RECORDED + timedelta(seconds=10), n=2)
    local = FakeDescriber("local", VALID_JSON, local=True)
    worker = _worker(config, db, [local], FakeNotifier(), RECORDED + timedelta(seconds=30))
    for _ in range(3):
        worker.run_once()
    record = db.latest_description(second)
    assert record is not None and record.throttled and record.summary is None
    assert len(local.calls) == 1


class _CreditExhausted(FakeDescriber):
    def describe(self, request: DescribeRequest) -> DescribeResult:
        result = super().describe(request)
        return replace(result, error="provider error: ClientError 402: Payment Required")


def test_exhausted_credit_alerts_even_when_the_job_fails(
    tmp_path: Path, synthetic_clip: Path
) -> None:
    db = Database(tmp_path / "db.sqlite")
    clip_id = _add_clip(db, tmp_path, synthetic_clip, RECORDED)
    notifier = FakeNotifier()
    lite = _CreditExhausted("lite", None)
    worker = _worker(_config(), db, [lite], notifier, RECORDED + timedelta(seconds=25))

    assert worker.run_once()
    assert db.job_status(clip_id, "describe") == "pending"  # retried later
    assert [n.title for n in notifier.sent] == ["Credito Gemini esaurito"]


def test_presence_active_stops_early_at_home_and_notifies_when_away(
    tmp_path: Path, synthetic_clip: Path
) -> None:
    from blink_describer.config import PresenceConfig
    from tests.test_chain import INSIDE_ONLY, TAMPERING

    presence = PresenceConfig.model_validate(
        {"mode": "active", "phones": {"Bruno": "aa:bb:cc:dd:ee:01"}}
    )
    config = _config(presence=presence)
    db = Database(tmp_path / "db.sqlite")
    noon = datetime(2026, 12, 8, 17, 0, tzinfo=UTC)  # 12:00 local: indoor window closed
    home_clip = _add_clip(db, tmp_path, synthetic_clip, noon, n=1)
    away_clip = _add_clip(db, tmp_path, synthetic_clip, noon + timedelta(hours=3), n=2)
    db.add_presence_scan(noon - timedelta(minutes=1), ["Bruno"])
    db.add_presence_scan(noon + timedelta(hours=3, minutes=-1), [])

    lite, hydro = FakeDescriber("lite", INSIDE_ONLY), FakeDescriber("hydro", TAMPERING)
    chain = DescriberChain(
        [lite, hydro],
        policy=config.notifications,
        stop_when_home=True,
        notify_indoor_when_away=True,
    )
    notifier = FakeNotifier()
    clock = [noon + timedelta(seconds=30)]
    worker = Worker(config, db, chain, [notifier], now=lambda: clock[0])

    assert worker.run_once()
    record = db.latest_description(home_clip)
    assert record is not None and not record.notify and not hydro.calls

    clock[0] = noon + timedelta(hours=3, seconds=30)
    assert worker.run_once()
    record = db.latest_description(away_clip)
    assert record is not None and record.notify
    assert record.notify_reasons == ("people_inside_nobody_home",)
    assert not hydro.calls


def test_pause_skips_description_and_describe_now_overrides(
    tmp_path: Path, synthetic_clip: Path
) -> None:
    db = Database(tmp_path / "db.sqlite")
    notifier = FakeNotifier()
    lite = FakeDescriber("lite", VALID_JSON, cost=0.0004)
    worker = _worker(_config(), db, [lite], notifier, RECORDED + timedelta(seconds=25))

    db.set_paused("Garage", True)
    first = _add_clip(db, tmp_path, synthetic_clip, RECORDED, n=1)
    assert worker.run_once()
    view = db.clip_view(first)
    assert view is not None and view.summary is None and view.chain_path == "paused"
    assert not view.throttled and not lite.calls

    db.set_paused("Garage", False)
    db.set_paused(None, True)  # everything paused
    second = _add_clip(db, tmp_path, synthetic_clip, RECORDED + timedelta(seconds=5), n=2)
    assert worker.run_once()
    assert db.latest_description(second) is not None and not lite.calls

    db.requeue(first, "describe_now", RECORDED)  # 'Analizza ora' in the app
    assert worker.run_once()
    record = db.latest_description(first)
    assert record is not None and record.summary is not None and len(lite.calls) == 1
    assert db.job_status(first, "describe_now") == "done"


def test_pause_state_storage(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    assert db.pause_state() == (False, set()) and not db.is_paused("Deck")
    db.set_paused("Deck", True)
    assert db.is_paused("Deck") and not db.is_paused("Garage") and not db.is_paused(None)
    db.set_paused(None, True)
    assert db.is_paused("Garage") and db.pause_state() == (True, {"Deck"})
    db.set_paused(None, False)
    db.set_paused("Deck", False)
    assert db.pause_state() == (False, set())


def test_reanalysis_replaces_description_without_notifying_twice(
    tmp_path: Path, synthetic_clip: Path
) -> None:
    db = Database(tmp_path / "db.sqlite")
    clip_id = _add_clip(db, tmp_path, synthetic_clip, RECORDED)
    notifier = FakeNotifier()
    lite = FakeDescriber("lite", VALID_JSON, cost=0.0004)
    worker = _worker(_config(), db, [lite], notifier, RECORDED + timedelta(seconds=25))
    assert worker.run_once() and worker.run_once()  # describe + notify
    assert len(notifier.sent) == 1

    db.requeue(clip_id, "describe_now", RECORDED)  # 'Rianalizza' in the app
    assert worker.run_once()
    record = db.latest_description(clip_id)
    assert record is not None and not record.notify and len(lite.calls) == 2
    assert not worker.run_once() and len(notifier.sent) == 1


def test_clips_of_one_event_share_a_notification(tmp_path: Path, synthetic_clip: Path) -> None:
    from tests.test_chain import TAMPERING

    db = Database(tmp_path / "db.sqlite")
    notifier = FakeNotifier(channel="webpush")
    clock = [RECORDED + timedelta(seconds=25)]
    package = FakeDescriber("lite", VALID_JSON)
    worker = Worker(_config(), db, DescriberChain([package]), [notifier], now=lambda: clock[0])

    def process(n: int, offset_s: int, w: Worker = worker) -> Notification:
        _add_clip(db, tmp_path, synthetic_clip, RECORDED + timedelta(seconds=offset_s), n=n)
        clock[0] = RECORDED + timedelta(seconds=offset_s + 25)
        assert w.run_once() and w.run_once()  # describe + notify
        return notifier.sent[-1]

    first = process(1, 0)
    second = process(2, 60)  # same camera, 1 minute later, same reasons
    assert first.tag == second.tag and not first.silent and second.silent
    assert second.title.endswith("· 2 clip")

    unusual = Worker(
        _config(), db, DescriberChain([FakeDescriber("hydro", TAMPERING)]), [notifier],
        now=lambda: clock[0],
    )  # fmt: skip
    third = process(3, 120, unusual)  # a new reason: rings again in the same event
    assert third.tag == first.tag and not third.silent and third.title.endswith("· 3 clip")

    later = process(4, 900)  # beyond the 3-minute window: a new event
    assert later.tag != first.tag and not later.silent and "clip" not in later.title.split("·")[-1]


def test_paths_outside_the_archive_are_refused(tmp_path: Path, synthetic_clip: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    clip_id = _add_clip(db, tmp_path, synthetic_clip, RECORDED)
    db._conn.execute("UPDATE clips SET archive_path = '/etc/passwd' WHERE id = ?", (clip_id,))
    lite = FakeDescriber("lite", VALID_JSON)
    worker = _worker(_config(), db, [lite], FakeNotifier(), RECORDED + timedelta(seconds=25))
    assert worker.run_once()
    assert not lite.calls and db.job_status(clip_id, "describe") == "pending"


def test_archive_copy_never_follows_a_planted_symlink(tmp_path: Path) -> None:
    from blink_describer.ingest.service import _copy_with_hash

    source = tmp_path / "src.mp4"
    source.write_bytes(b"video")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    target = tmp_path / "clips" / "a.mp4"
    target.parent.mkdir()
    (target.parent / "a.mp4.part").symlink_to(victim)
    _copy_with_hash(source, target)
    assert victim.read_text() == "keep me" and target.read_bytes() == b"video"
