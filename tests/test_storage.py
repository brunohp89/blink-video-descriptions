from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.storage import Database

T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def _clip(
    db: Database, rel: str, recorded: datetime, tmp: Path, size: int = 10, mtime: float = 1.0
) -> int:
    db.ledger_observe(rel, size, mtime, T0)
    return db.add_clip(
        camera="Deck",
        recorded_at_utc=recorded,
        duration_s=5.0,
        rel_path=rel,
        archive_path=tmp / rel.replace("/", "_"),
        size_bytes=10,
        sha256="x",
        source="test",
        now=T0,
    )


def test_ledger_stability_and_changes(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    assert db.ledger_observe("a.mp4", 100, 1.0, T0).stable_count == 1
    assert db.ledger_observe("a.mp4", 200, 2.0, T0).stable_count == 1  # still growing
    assert db.ledger_observe("a.mp4", 200, 2.0, T0).stable_count == 2
    clip_id = _clip(db, "a.mp4", T0, tmp_path, size=200, mtime=2.0)
    archived = db.ledger_observe("a.mp4", 200, 2.0, T0)
    assert archived.archived and archived.clip_id == clip_id
    # The same path reappearing with other content is treated as a new clip.
    assert not db.ledger_observe("a.mp4", 300, 3.0, T0).archived


def test_jobs_claim_in_recording_order_retry_and_dead(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    late = _clip(db, "late.mp4", T0 + timedelta(minutes=5), tmp_path)
    early = _clip(db, "early.mp4", T0, tmp_path)
    db.enqueue(late, "describe", T0)
    db.enqueue(early, "describe", T0)
    db.enqueue(early, "describe", T0)  # duplicate ignored
    job = db.claim_job(T0)
    assert job is not None and job.clip_id == early and job.attempts == 1
    db.fail_job(job.id, "boom", T0 + timedelta(minutes=1), T0)
    second = db.claim_job(T0)
    assert second is not None and second.clip_id == late
    assert db.claim_job(T0) is None  # the failed one is not due yet
    retried = db.claim_job(T0 + timedelta(minutes=1))
    assert retried is not None and retried.id == job.id and retried.attempts == 2
    db.fail_job(retried.id, "boom again", None, T0)
    assert db.job_status(early, "describe") == "dead"
    assert db.requeue_running(T0) == 1  # 'late' was left running
    assert db.job_status(late, "describe") == "pending"


def test_descriptions_and_cost(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    clip_id = _clip(db, "a.mp4", T0, tmp_path)
    for cost in (0.001, 0.002):
        db.add_description(
            clip_id=clip_id,
            backend="b",
            provider="p",
            model="m",
            summary="Un cane è sulla terrazza.",
            description={"animals": ["dog"]},
            raw_text="{}",
            chain_path="b:found",
            throttled=False,
            latency_ms=10,
            cost_usd=cost,
            notify=True,
            notify_reasons=("animals",),
            now=T0,
        )
    latest = db.latest_description(clip_id)
    assert latest is not None and latest.notify_reasons == ("animals",)
    assert latest.description == {"animals": ["dog"]}
    assert abs(db.monthly_cost(T0) - 0.003) < 1e-9
