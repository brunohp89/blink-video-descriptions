"""SQLite storage: clip archive index, ingest ledger, job queue, descriptions, notifications.

One ``Database`` object per thread (SQLite connections must not be shared across
threads). WAL mode lets the ingest and worker threads read and write concurrently.
All timestamps are ISO 8601 strings in UTC.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS clips (
    id INTEGER PRIMARY KEY,
    camera TEXT,
    recorded_at_utc TEXT NOT NULL,
    duration_s REAL NOT NULL,
    rel_path TEXT NOT NULL,          -- path inside the gadget image
    archive_path TEXT NOT NULL UNIQUE,
    thumb_path TEXT,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS clips_camera_time ON clips (camera, recorded_at_utc);

CREATE TABLE IF NOT EXISTS ingest_ledger (
    rel_path TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    mtime REAL NOT NULL,
    stable_count INTEGER NOT NULL,
    first_seen_at TEXT NOT NULL,
    clip_id INTEGER REFERENCES clips (id),
    archived_at TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    clip_id INTEGER NOT NULL REFERENCES clips (id),
    kind TEXT NOT NULL,              -- describe | notify
    status TEXT NOT NULL,            -- pending | running | done | dead
    attempts INTEGER NOT NULL DEFAULT 0,
    next_run_at TEXT NOT NULL,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (clip_id, kind)
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs (status, next_run_at);

CREATE TABLE IF NOT EXISTS descriptions (
    id INTEGER PRIMARY KEY,
    clip_id INTEGER NOT NULL REFERENCES clips (id),
    backend TEXT,
    provider TEXT,
    model TEXT,
    summary TEXT,
    description_json TEXT,
    raw_text TEXT,
    chain_path TEXT NOT NULL,
    throttled INTEGER NOT NULL,
    latency_ms INTEGER,
    cost_usd REAL NOT NULL,
    notify INTEGER NOT NULL,
    notify_reasons TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS descriptions_clip ON descriptions (clip_id);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    clip_id INTEGER NOT NULL REFERENCES clips (id),
    channel TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL
);
"""


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


@dataclass(frozen=True)
class LedgerEntry:
    rel_path: str
    size_bytes: int
    mtime: float
    stable_count: int
    clip_id: int | None

    @property
    def archived(self) -> bool:
        return self.clip_id is not None


@dataclass(frozen=True)
class ClipRecord:
    id: int
    camera: str | None
    recorded_at_utc: datetime
    duration_s: float
    rel_path: str
    archive_path: Path
    thumb_path: Path | None
    size_bytes: int


@dataclass(frozen=True)
class Job:
    id: int
    clip_id: int
    kind: str
    attempts: int


@dataclass(frozen=True)
class DescriptionRecord:
    clip_id: int
    summary: str | None
    description: dict[str, Any] | None
    throttled: bool
    notify: bool
    notify_reasons: tuple[str, ...]


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # --- ingest ledger -------------------------------------------------------------

    def ledger_observe(self, rel_path: str, size: int, mtime: float, now: datetime) -> LedgerEntry:
        """Record one scan of a file and return its ledger entry.

        ``stable_count`` counts consecutive scans with the same size and mtime. An
        archived file that reappears with different size or mtime is treated as new.
        """
        row = self._conn.execute(
            "SELECT * FROM ingest_ledger WHERE rel_path = ?", (rel_path,)
        ).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO ingest_ledger (rel_path, size_bytes, mtime, stable_count,"
                " first_seen_at) VALUES (?, ?, ?, 1, ?)",
                (rel_path, size, mtime, to_iso(now)),
            )
            return LedgerEntry(rel_path, size, mtime, 1, None)
        unchanged = row["size_bytes"] == size and row["mtime"] == mtime
        if row["clip_id"] is not None and unchanged:
            return LedgerEntry(rel_path, size, mtime, row["stable_count"], row["clip_id"])
        if unchanged:
            count = row["stable_count"] + 1
            self._conn.execute(
                "UPDATE ingest_ledger SET stable_count = ? WHERE rel_path = ?", (count, rel_path)
            )
            return LedgerEntry(rel_path, size, mtime, count, None)
        self._conn.execute(
            "UPDATE ingest_ledger SET size_bytes = ?, mtime = ?, stable_count = 1,"
            " clip_id = NULL, archived_at = NULL WHERE rel_path = ?",
            (size, mtime, rel_path),
        )
        return LedgerEntry(rel_path, size, mtime, 1, None)

    # --- clips -------------------------------------------------------------------

    def add_clip(
        self,
        *,
        camera: str | None,
        recorded_at_utc: datetime,
        duration_s: float,
        rel_path: str,
        archive_path: Path,
        size_bytes: int,
        sha256: str,
        source: str,
        now: datetime,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO clips (camera, recorded_at_utc, duration_s, rel_path, archive_path,"
            " size_bytes, sha256, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                camera,
                to_iso(recorded_at_utc),
                duration_s,
                rel_path,
                str(archive_path),
                size_bytes,
                sha256,
                source,
                to_iso(now),
            ),
        )
        clip_id = int(cur.lastrowid or 0)
        self._conn.execute(
            "UPDATE ingest_ledger SET clip_id = ?, archived_at = ? WHERE rel_path = ?",
            (clip_id, to_iso(now), rel_path),
        )
        return clip_id

    def get_clip(self, clip_id: int) -> ClipRecord:
        row = self._conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
        if row is None:
            raise KeyError(f"clip {clip_id} not found")
        return ClipRecord(
            id=row["id"],
            camera=row["camera"],
            recorded_at_utc=from_iso(row["recorded_at_utc"]),
            duration_s=row["duration_s"],
            rel_path=row["rel_path"],
            archive_path=Path(row["archive_path"]),
            thumb_path=Path(row["thumb_path"]) if row["thumb_path"] else None,
            size_bytes=row["size_bytes"],
        )

    def set_thumb(self, clip_id: int, path: Path) -> None:
        self._conn.execute("UPDATE clips SET thumb_path = ? WHERE id = ?", (str(path), clip_id))

    # --- jobs --------------------------------------------------------------------

    def enqueue(self, clip_id: int, kind: str, run_at: datetime) -> None:
        stamp = to_iso(run_at)
        self._conn.execute(
            "INSERT OR IGNORE INTO jobs (clip_id, kind, status, next_run_at, created_at,"
            " updated_at) VALUES (?, ?, 'pending', ?, ?, ?)",
            (clip_id, kind, stamp, stamp, stamp),
        )

    def claim_job(self, now: datetime) -> Job | None:
        """Atomically take the oldest due job (by clip recording time)."""
        row = self._conn.execute(
            "UPDATE jobs SET status = 'running', attempts = attempts + 1, updated_at = ?"
            " WHERE id = (SELECT jobs.id FROM jobs JOIN clips ON clips.id = jobs.clip_id"
            "   WHERE jobs.status = 'pending' AND jobs.next_run_at <= ?"
            "   ORDER BY clips.recorded_at_utc, jobs.id LIMIT 1)"
            " RETURNING id, clip_id, kind, attempts",
            (to_iso(now), to_iso(now)),
        ).fetchone()
        if row is None:
            return None
        return Job(row["id"], row["clip_id"], row["kind"], row["attempts"])

    def complete_job(self, job_id: int, now: datetime) -> None:
        self._conn.execute(
            "UPDATE jobs SET status = 'done', last_error = NULL, updated_at = ? WHERE id = ?",
            (to_iso(now), job_id),
        )

    def fail_job(self, job_id: int, error: str, retry_at: datetime | None, now: datetime) -> None:
        """Reschedule at ``retry_at``, or mark dead when it is None."""
        if retry_at is None:
            self._conn.execute(
                "UPDATE jobs SET status = 'dead', last_error = ?, updated_at = ? WHERE id = ?",
                (error[:2000], to_iso(now), job_id),
            )
        else:
            self._conn.execute(
                "UPDATE jobs SET status = 'pending', last_error = ?, next_run_at = ?,"
                " updated_at = ? WHERE id = ?",
                (error[:2000], to_iso(retry_at), to_iso(now), job_id),
            )

    def requeue_running(self, now: datetime) -> int:
        """After a crash, jobs left 'running' go back to the queue."""
        cur = self._conn.execute(
            "UPDATE jobs SET status = 'pending', next_run_at = ?, updated_at = ?"
            " WHERE status = 'running'",
            (to_iso(now), to_iso(now)),
        )
        return cur.rowcount

    def job_status(self, clip_id: int, kind: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM jobs WHERE clip_id = ? AND kind = ?", (clip_id, kind)
        ).fetchone()
        return None if row is None else str(row["status"])

    # --- descriptions and notifications ----------------------------------------------

    def add_description(
        self,
        *,
        clip_id: int,
        backend: str | None,
        provider: str | None,
        model: str | None,
        summary: str | None,
        description: dict[str, Any] | None,
        raw_text: str | None,
        chain_path: str,
        throttled: bool,
        latency_ms: int | None,
        cost_usd: float,
        notify: bool,
        notify_reasons: tuple[str, ...],
        now: datetime,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO descriptions (clip_id, backend, provider, model, summary,"
            " description_json, raw_text, chain_path, throttled, latency_ms, cost_usd,"
            " notify, notify_reasons, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clip_id,
                backend,
                provider,
                model,
                summary,
                json.dumps(description, ensure_ascii=False) if description is not None else None,
                raw_text,
                chain_path,
                int(throttled),
                latency_ms,
                cost_usd,
                int(notify),
                ";".join(notify_reasons),
                to_iso(now),
            ),
        )
        return int(cur.lastrowid or 0)

    def latest_description(self, clip_id: int) -> DescriptionRecord | None:
        row = self._conn.execute(
            "SELECT * FROM descriptions WHERE clip_id = ? ORDER BY id DESC LIMIT 1", (clip_id,)
        ).fetchone()
        if row is None:
            return None
        return DescriptionRecord(
            clip_id=row["clip_id"],
            summary=row["summary"],
            description=json.loads(row["description_json"]) if row["description_json"] else None,
            throttled=bool(row["throttled"]),
            notify=bool(row["notify"]),
            notify_reasons=tuple(r for r in row["notify_reasons"].split(";") if r),
        )

    def add_notification(
        self, clip_id: int, channel: str, title: str, message: str, now: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO notifications (clip_id, channel, sent_at, title, message)"
            " VALUES (?, ?, ?, ?, ?)",
            (clip_id, channel, to_iso(now), title, message),
        )

    def monthly_cost(self, now: datetime) -> float:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM descriptions"
            " WHERE substr(created_at, 1, 7) = ?",
            (to_iso(now)[:7],),
        ).fetchone()
        return float(row["total"])
