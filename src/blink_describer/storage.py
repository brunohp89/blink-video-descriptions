"""SQLite storage: clip archive index, ingest ledger, job queue, descriptions, notifications.

One ``Database`` object per thread (SQLite connections must not be shared across
threads). WAL mode lets the ingest and worker threads read and write concurrently.
All timestamps are ISO 8601 strings in UTC.
"""

from __future__ import annotations

import json
import os
import sqlite3
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
    chain_steps TEXT,                -- JSON: each describer tried, its outcome and summary
    throttled INTEGER NOT NULL,
    latency_ms INTEGER,
    cost_usd REAL NOT NULL,
    notify INTEGER NOT NULL,
    notify_reasons TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS descriptions_clip ON descriptions (clip_id);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint TEXT PRIMARY KEY,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    user_agent TEXT,
    created_at TEXT NOT NULL,
    digest INTEGER NOT NULL DEFAULT 1,  -- this phone wants the evening digest
    system INTEGER NOT NULL DEFAULT 0   -- and the system alerts (off: clips only)
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    clip_id INTEGER NOT NULL REFERENCES clips (id),
    channel TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    event_tag TEXT                   -- clips grouped in one phone notification
);

-- Gemini prepay balance as read by the user in AI Studio (no API exposes it).
CREATE TABLE IF NOT EXISTS balance_snapshots (
    id INTEGER PRIMARY KEY,
    amount_usd REAL NOT NULL,
    recorded_at TEXT NOT NULL
);

-- One row per presence scan: which configured phones answered on the home Wi-Fi.
CREATE TABLE IF NOT EXISTS presence_scans (
    id INTEGER PRIMARY KEY,
    scanned_at TEXT NOT NULL,
    seen TEXT NOT NULL               -- phone names separated by ';' (empty: none)
);
CREATE INDEX IF NOT EXISTS presence_scans_time ON presence_scans (scanned_at);

-- What the family says about a description: confirmed, or wrong with the right facts
-- (same meaning as the Phase 0a labels) and a note. Kept per description, so a
-- re-analysis gets its own rating and the history stays.
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY,
    clip_id INTEGER NOT NULL REFERENCES clips (id),
    description_id INTEGER REFERENCES descriptions (id),
    created_at TEXT NOT NULL,
    correct INTEGER NOT NULL,
    people_outside INTEGER NOT NULL,
    people_inside INTEGER NOT NULL,
    animals TEXT NOT NULL,           -- species separated by ';'
    vehicles INTEGER NOT NULL,
    package INTEGER NOT NULL,
    unusual INTEGER NOT NULL,
    note TEXT,
    author TEXT                      -- who rated (one person per phone); NULL: unknown
);
CREATE INDEX IF NOT EXISTS feedback_clip ON feedback (clip_id);

-- AI costs not tied to a clip (e.g. natural-language search questions).
CREATE TABLE IF NOT EXISTS extra_costs (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    cost_usd REAL NOT NULL
);

-- Logins to the web app, ok or wrong password (read by access.py). Address, country
-- and Cloudflare Access account come from Cloudflare's headers. Kept 90 days.
CREATE TABLE IF NOT EXISTS web_logins (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    ip TEXT NOT NULL,
    country TEXT,
    email TEXT,
    agent TEXT
);
CREATE INDEX IF NOT EXISTS web_logins_at ON web_logins (created_at);

-- Small key/value state (e.g. which balance snapshot already raised an alert).
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def fold(text: str | None) -> str:
    """Lower case without accents, for search ("Perché" -> "perche")."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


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


# Notifications about the system rather than the clips: only to the phones that want
# them (Diagnostica > Notifiche su questo telefono). The watchdog applies the same rule.
SYSTEM_CATEGORIES = frozenset({"system", "health", "security"})


@dataclass(frozen=True)
class WebLogin:
    at: datetime
    ok: bool
    ip: str
    country: str | None
    email: str | None


@dataclass(frozen=True)
class PushSubscription:
    endpoint: str
    p256dh: str
    auth: str


@dataclass(frozen=True)
class ClipView:
    """One clip with its latest description, for the web app."""

    id: int
    camera: str | None
    recorded_at_utc: datetime
    duration_s: float
    has_thumb: bool
    summary: str | None
    description: dict[str, Any] | None
    throttled: bool
    notified: bool
    notify_reasons: tuple[str, ...]
    backend: str | None
    provider: str | None
    model: str | None
    cost_usd: float
    chain_path: str | None = None


@dataclass(frozen=True)
class BalanceSnapshot:
    id: int
    amount_usd: float
    recorded_at: datetime


@dataclass(frozen=True)
class ModelUsage:
    """Clips whose final description came from one model, with the chain's cost."""

    provider: str | None  # None: clip stored without a description (throttled)
    model: str | None
    clips: int
    cost_usd: float


@dataclass(frozen=True)
class FeedbackFacts:
    """What is really in a clip (the family's answer)."""

    people_outside: int
    people_inside: int
    animals: tuple[str, ...]
    vehicles: bool
    package: bool
    unusual: bool


@dataclass(frozen=True)
class FeedbackRecord:
    clip_id: int
    description_id: int | None
    created_at: datetime
    correct: bool
    facts: FeedbackFacts
    note: str | None
    author: str | None = None
    # The rated description and its clip, for statistics and the export.
    camera: str | None = None
    recorded_at_utc: datetime | None = None
    archive_path: Path | None = None
    provider: str | None = None
    model: str | None = None
    summary: str | None = None
    chain_path: str | None = None


@dataclass(frozen=True)
class QueueStats:
    pending: int
    running: int
    dead: int
    last_error: str | None  # of the most recently failed job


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
        self._conn.create_function("fold", 1, fold, deterministic=True)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._share_with_group(path)

    @staticmethod
    def _share_with_group(path: Path) -> None:
        """Keep the database group-writable (the web app shares it) even when root creates
        it with a strict umask; SQLite gives the -wal/-shm files the same mode."""
        try:
            stat = path.stat()
            if stat.st_uid == os.geteuid() and stat.st_mode & 0o060 != 0o060:
                path.chmod((stat.st_mode | 0o060) & 0o7777)
        except OSError:
            pass

    def _migrate(self) -> None:
        """Columns added after the first release (CREATE TABLE IF NOT EXISTS skips them)."""
        self._add_column("notifications", "event_tag", "TEXT")
        self._add_column("feedback", "author", "TEXT")
        self._add_column("push_subscriptions", "digest", "INTEGER NOT NULL DEFAULT 1")
        # Off on every phone, also those already there.
        self._add_column("push_subscriptions", "system", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("descriptions", "chain_steps", "TEXT")

    def _add_column(self, table: str, column: str, definition: str) -> None:
        columns = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
        if column in columns:
            return
        try:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError as exc:
            # The service opens the database from several threads at start: another one
            # may have added the column between the check and the ALTER.
            if "duplicate column name" not in str(exc):
                raise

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

    def archived_ledger(self) -> dict[str, tuple[int, Path]]:
        """rel_path -> (size, archive copy) of every gadget file copied to the archive."""
        rows = self._conn.execute(
            "SELECT l.rel_path, l.size_bytes, c.archive_path FROM ingest_ledger l"
            " JOIN clips c ON c.id = l.clip_id"
        )
        return {str(r["rel_path"]): (int(r["size_bytes"]), Path(r["archive_path"])) for r in rows}

    def last_seen_on_image(self) -> datetime | None:
        """When the most recent new file appeared on the gadget image."""
        row = self._conn.execute("SELECT MAX(first_seen_at) AS t FROM ingest_ledger").fetchone()
        return from_iso(row["t"]) if row["t"] else None

    def unarchived_count(self) -> int:
        """Files seen on the image but not archived yet (e.g. still being written)."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM ingest_ledger WHERE clip_id IS NULL"
        ).fetchone()
        return int(row["n"])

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

    def requeue(self, clip_id: int, kind: str, run_at: datetime) -> None:
        """Queue a job again even if it already ran (fresh attempts)."""
        stamp = to_iso(run_at)
        self._conn.execute(
            "INSERT INTO jobs (clip_id, kind, status, next_run_at, created_at, updated_at)"
            " VALUES (?, ?, 'pending', ?, ?, ?) ON CONFLICT (clip_id, kind) DO UPDATE SET"
            " status = 'pending', attempts = 0, last_error = NULL,"
            " next_run_at = excluded.next_run_at, updated_at = excluded.updated_at",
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
        chain_steps: Sequence[dict[str, Any]] | None = None,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO descriptions (clip_id, backend, provider, model, summary,"
            " description_json, raw_text, chain_path, chain_steps, throttled, latency_ms,"
            " cost_usd, notify, notify_reasons, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clip_id,
                backend,
                provider,
                model,
                summary,
                json.dumps(description, ensure_ascii=False) if description is not None else None,
                raw_text,
                chain_path,
                json.dumps(list(chain_steps), ensure_ascii=False) if chain_steps else None,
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
        self,
        clip_id: int,
        channel: str,
        title: str,
        message: str,
        now: datetime,
        event_tag: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO notifications (clip_id, channel, sent_at, title, message, event_tag)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (clip_id, channel, to_iso(now), title, message, event_tag),
        )

    def recent_event(self, camera: str | None, since: datetime) -> str | None:
        """Tag of the latest notification for this camera sent since ``since``."""
        row = self._conn.execute(
            "SELECT n.event_tag FROM notifications n JOIN clips c ON c.id = n.clip_id"
            " WHERE c.camera IS ? AND n.sent_at >= ? AND n.event_tag IS NOT NULL"
            " ORDER BY n.id DESC LIMIT 1",
            (camera, to_iso(since)),
        ).fetchone()
        return None if row is None else str(row["event_tag"])

    def event_clips(self, event_tag: str) -> tuple[int, set[str]]:
        """How many clips an event has and every notification reason among them."""
        rows = self._conn.execute(
            "SELECT DISTINCT n.clip_id, d.notify_reasons FROM notifications n"
            " LEFT JOIN descriptions d ON d.id ="
            " (SELECT MAX(id) FROM descriptions WHERE clip_id = n.clip_id)"
            " WHERE n.event_tag = ?",
            (event_tag,),
        ).fetchall()
        reasons = {r for row in rows for r in (row["notify_reasons"] or "").split(";") if r}
        return len({row["clip_id"] for row in rows}), reasons

    def latest_description_id(self, clip_id: int) -> int | None:
        row = self._conn.execute(
            "SELECT MAX(id) AS id FROM descriptions WHERE clip_id = ?", (clip_id,)
        ).fetchone()
        return None if row["id"] is None else int(row["id"])

    # --- feedback ----------------------------------------------------------------------

    def add_feedback(
        self,
        clip_id: int,
        description_id: int | None,
        correct: bool,
        facts: FeedbackFacts,
        note: str | None,
        now: datetime,
        author: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO feedback (clip_id, description_id, created_at, correct,"
            " people_outside, people_inside, animals, vehicles, package, unusual, note,"
            " author) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clip_id,
                description_id,
                to_iso(now),
                int(correct),
                facts.people_outside,
                facts.people_inside,
                ";".join(facts.animals),
                int(facts.vehicles),
                int(facts.package),
                int(facts.unusual),
                note,
                author,
            ),
        )

    _FEEDBACK_SQL = (
        "SELECT f.*, c.camera, c.recorded_at_utc, c.archive_path,"
        " d.provider, d.model, d.summary, d.chain_path"
        " FROM feedback f JOIN clips c ON c.id = f.clip_id"
        " LEFT JOIN descriptions d ON d.id = f.description_id"
    )

    @staticmethod
    def _feedback(row: sqlite3.Row) -> FeedbackRecord:
        return FeedbackRecord(
            clip_id=row["clip_id"],
            description_id=row["description_id"],
            created_at=from_iso(row["created_at"]),
            correct=bool(row["correct"]),
            facts=FeedbackFacts(
                people_outside=row["people_outside"],
                people_inside=row["people_inside"],
                animals=tuple(a for a in row["animals"].split(";") if a),
                vehicles=bool(row["vehicles"]),
                package=bool(row["package"]),
                unusual=bool(row["unusual"]),
            ),
            note=row["note"],
            author=row["author"],
            camera=row["camera"],
            recorded_at_utc=from_iso(row["recorded_at_utc"]),
            archive_path=Path(row["archive_path"]),
            provider=row["provider"],
            model=row["model"],
            summary=row["summary"],
            chain_path=row["chain_path"],
        )

    def latest_feedback(self, clip_id: int) -> FeedbackRecord | None:
        row = self._conn.execute(
            self._FEEDBACK_SQL + " WHERE f.clip_id = ? ORDER BY f.id DESC LIMIT 1", (clip_id,)
        ).fetchone()
        return None if row is None else self._feedback(row)

    def feedback_by_author(self, clip_id: int, description_id: int | None) -> list[FeedbackRecord]:
        """Each person's latest rating of one description, oldest first."""
        rows = self._conn.execute(
            self._FEEDBACK_SQL
            + " WHERE f.clip_id = ? AND f.description_id IS ? AND f.id = (SELECT MAX(id)"
            " FROM feedback g WHERE g.clip_id = f.clip_id"
            " AND g.description_id IS f.description_id AND g.author IS f.author)"
            " ORDER BY f.id",
            (clip_id, description_id),
        )
        return [self._feedback(r) for r in rows]

    def feedback_list(self, start_utc: datetime | None = None) -> list[FeedbackRecord]:
        """Each person's latest rating of each rated description, clips recorded since
        ``start_utc``, newest clip first."""
        sql = (
            self._FEEDBACK_SQL + " WHERE f.id = (SELECT MAX(id) FROM feedback g"
            " WHERE g.clip_id = f.clip_id AND g.description_id IS f.description_id"
            " AND g.author IS f.author)"
        )
        params: list[Any] = []
        if start_utc is not None:
            sql += " AND c.recorded_at_utc >= ?"
            params.append(to_iso(start_utc))
        sql += " ORDER BY c.recorded_at_utc DESC, f.id DESC"
        return [self._feedback(r) for r in self._conn.execute(sql, params)]

    def failing_describe_error(self, created_before: datetime) -> str | None:
        """Last error of a describe job queued before ``created_before`` that is still
        failing (pending with an error, or dead); None if there is none."""
        row = self._conn.execute(
            "SELECT last_error FROM jobs WHERE kind IN ('describe', 'describe_now')"
            " AND status IN ('pending', 'dead') AND last_error IS NOT NULL"
            " AND created_at <= ? ORDER BY updated_at DESC LIMIT 1",
            (to_iso(created_before),),
        ).fetchone()
        return None if row is None else str(row["last_error"])

    def descriptions_since(self, start_utc: datetime) -> int:
        """Clips that got a real description (with a summary) since ``start_utc``."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM descriptions WHERE summary IS NOT NULL AND created_at >= ?",
            (to_iso(start_utc),),
        ).fetchone()
        return int(row["n"])

    def was_notified(self, clip_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM notifications WHERE clip_id = ? LIMIT 1", (clip_id,)
        ).fetchone()
        return row is not None

    _COSTS = (
        "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM ("
        " SELECT created_at, cost_usd FROM descriptions"
        " UNION ALL SELECT created_at, cost_usd FROM extra_costs)"
    )

    def monthly_cost(self, now: datetime) -> float:
        """AI spend of the calendar month (UTC) of ``now``: descriptions and searches."""
        row = self._conn.execute(
            self._COSTS + " WHERE substr(created_at, 1, 7) = ?", (to_iso(now)[:7],)
        ).fetchone()
        return float(row["total"])

    def cost_since(self, start_utc: datetime) -> float:
        row = self._conn.execute(
            self._COSTS + " WHERE created_at >= ?", (to_iso(start_utc),)
        ).fetchone()
        return float(row["total"])

    def extra_costs_summary(
        self, start_utc: datetime | None = None
    ) -> dict[str, tuple[int, float]]:
        """kind -> (number of calls, cost) of the AI costs not tied to a clip."""
        sql = "SELECT kind, COUNT(*) AS n, COALESCE(SUM(cost_usd), 0) AS cost FROM extra_costs"
        params: list[Any] = []
        if start_utc is not None:
            sql += " WHERE created_at >= ?"
            params.append(to_iso(start_utc))
        sql += " GROUP BY kind"
        return {
            str(r["kind"]): (int(r["n"]), float(r["cost"])) for r in self._conn.execute(sql, params)
        }

    def add_extra_cost(self, kind: str, cost_usd: float, now: datetime) -> None:
        self._conn.execute(
            "INSERT INTO extra_costs (created_at, kind, cost_usd) VALUES (?, ?, ?)",
            (to_iso(now), kind, cost_usd),
        )

    def add_web_login(
        self,
        now: datetime,
        ok: bool,
        ip: str,
        country: str | None = None,
        email: str | None = None,
        agent: str | None = None,
    ) -> None:
        self._conn.execute(
            "DELETE FROM web_logins WHERE created_at < ?", (to_iso(now - timedelta(days=90)),)
        )
        self._conn.execute(
            "INSERT INTO web_logins (created_at, ok, ip, country, email, agent)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (to_iso(now), int(ok), ip[:64], country, email, (agent or "")[:200] or None),
        )

    def web_logins(self, since: datetime) -> list[WebLogin]:
        rows = self._conn.execute(
            "SELECT created_at, ok, ip, country, email FROM web_logins"
            " WHERE created_at >= ? ORDER BY created_at",
            (to_iso(since),),
        )
        return [
            WebLogin(from_iso(r["created_at"]), bool(r["ok"]), r["ip"], r["country"], r["email"])
            for r in rows
        ]

    # --- diagnostics -----------------------------------------------------------------

    def usage_by_model(self, start_utc: datetime | None = None) -> list[ModelUsage]:
        """Clips recorded since ``start_utc`` (all time when None) per final model.

        Grouped by recording time, like the timeline, not by when the description was
        written (a backlog described today still counts on the day it was recorded).
        One row per clip: its latest description. The cost of a row is the whole
        chain's cost for those clips: a clip finished by the stronger model also paid
        for the cheaper attempts before it.
        """
        sql = (
            "SELECT d.provider, d.model, COUNT(*) AS clips,"
            " COALESCE(SUM(d.cost_usd), 0) AS cost"
            " FROM clips c JOIN descriptions d ON d.id ="
            " (SELECT MAX(id) FROM descriptions WHERE clip_id = c.id)"
        )
        params: list[Any] = []
        if start_utc is not None:
            sql += " WHERE c.recorded_at_utc >= ?"
            params.append(to_iso(start_utc))
        sql += " GROUP BY d.provider, d.model ORDER BY clips DESC, d.provider, d.model"
        return [
            ModelUsage(r["provider"], r["model"], int(r["clips"]), float(r["cost"]))
            for r in self._conn.execute(sql, params)
        ]

    def count_chain_note(self, note: str, start_utc: datetime | None = None) -> int:
        """Clips recorded since ``start_utc`` whose latest chain trail has ``:<note>``."""
        sql = (
            "SELECT COUNT(*) AS n FROM clips c JOIN descriptions d ON d.id ="
            " (SELECT MAX(id) FROM descriptions WHERE clip_id = c.id)"
            " WHERE d.chain_path LIKE ?"
        )
        params: list[Any] = [f"%:{note}%"]
        if start_utc is not None:
            sql += " AND c.recorded_at_utc >= ?"
            params.append(to_iso(start_utc))
        return int(self._conn.execute(sql, params).fetchone()["n"])

    def queue_stats(self) -> QueueStats:
        counts = {
            r["status"]: int(r["n"])
            for r in self._conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
        }
        row = self._conn.execute(
            "SELECT last_error FROM jobs WHERE last_error IS NOT NULL"
            " ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        return QueueStats(
            pending=counts.get("pending", 0),
            running=counts.get("running", 0),
            dead=counts.get("dead", 0),
            last_error=row["last_error"] if row else None,
        )

    def last_clip_at(self) -> datetime | None:
        row = self._conn.execute("SELECT MAX(recorded_at_utc) AS t FROM clips").fetchone()
        return from_iso(row["t"]) if row["t"] else None

    def notification_count(self, start_utc: datetime | None = None) -> int:
        """Notified clips (one per clip, whatever the number of channels)."""
        sql = "SELECT COUNT(DISTINCT clip_id) AS n FROM notifications"
        params: list[Any] = []
        if start_utc is not None:
            sql += " WHERE sent_at >= ?"
            params.append(to_iso(start_utc))
        return int(self._conn.execute(sql, params).fetchone()["n"])

    # --- presence ---------------------------------------------------------------------

    def add_presence_scan(self, scanned_at: datetime, seen: Sequence[str]) -> None:
        self._conn.execute(
            "INSERT INTO presence_scans (scanned_at, seen) VALUES (?, ?)",
            (to_iso(scanned_at), ";".join(sorted(seen))),
        )

    def presence_scans(
        self, start_utc: datetime, end_utc: datetime
    ) -> list[tuple[datetime, tuple[str, ...]]]:
        rows = self._conn.execute(
            "SELECT scanned_at, seen FROM presence_scans"
            " WHERE scanned_at >= ? AND scanned_at <= ? ORDER BY scanned_at",
            (to_iso(start_utc), to_iso(end_utc)),
        )
        return [
            (from_iso(r["scanned_at"]), tuple(n for n in r["seen"].split(";") if n)) for r in rows
        ]

    def prune_presence(self, before_utc: datetime) -> None:
        self._conn.execute("DELETE FROM presence_scans WHERE scanned_at < ?", (to_iso(before_utc),))

    # --- Gemini balance and settings -------------------------------------------------

    def add_balance(self, amount_usd: float, now: datetime) -> int:
        cur = self._conn.execute(
            "INSERT INTO balance_snapshots (amount_usd, recorded_at) VALUES (?, ?)",
            (amount_usd, to_iso(now)),
        )
        return int(cur.lastrowid or 0)

    def latest_balance(self) -> BalanceSnapshot | None:
        row = self._conn.execute(
            "SELECT * FROM balance_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return BalanceSnapshot(row["id"], float(row["amount_usd"]), from_iso(row["recorded_at"]))

    def get_setting(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def delete_setting(self, key: str) -> None:
        self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    # AI description pause: everything, or one camera.
    _PAUSE_ALL = "pause:all"
    _PAUSE_CAMERA = "pause:camera:"

    def set_paused(self, camera: str | None, paused: bool) -> None:
        key = self._PAUSE_ALL if camera is None else self._PAUSE_CAMERA + camera
        if paused:
            self.set_setting(key, "1")
        else:
            self.delete_setting(key)

    def pause_state(self) -> tuple[bool, set[str]]:
        """(everything paused, cameras paused one by one)."""
        rows = self._conn.execute("SELECT key FROM settings WHERE key LIKE 'pause:%'")
        keys = [str(r["key"]) for r in rows]
        cameras = {k[len(self._PAUSE_CAMERA) :] for k in keys if k.startswith(self._PAUSE_CAMERA)}
        return self._PAUSE_ALL in keys, cameras

    def is_paused(self, camera: str | None) -> bool:
        everything, cameras = self.pause_state()
        return everything or (camera is not None and camera in cameras)

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # --- push subscriptions --------------------------------------------------------

    def add_push_subscription(
        self, sub: PushSubscription, user_agent: str | None, now: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO push_subscriptions (endpoint, p256dh, auth, user_agent, created_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT (endpoint) DO UPDATE SET"
            " p256dh = excluded.p256dh, auth = excluded.auth, user_agent = excluded.user_agent",
            (sub.endpoint, sub.p256dh, sub.auth, user_agent, to_iso(now)),
        )

    def remove_push_subscription(self, endpoint: str) -> None:
        self._conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def push_subscription_count(self) -> int:
        return int(
            self._conn.execute("SELECT COUNT(*) AS n FROM push_subscriptions").fetchone()["n"]
        )

    def push_subscriptions(self, category: str | None = None) -> list[PushSubscription]:
        """Phones to notify. Clips go to every phone; the system alerts
        (``SYSTEM_CATEGORIES``) only to the phones that turned them on. The evening
        digest comes in two versions: ``digest`` with the system line, for the phones
        that want system alerts, and ``digest-clips`` without it, for the others."""
        sql = "SELECT endpoint, p256dh, auth FROM push_subscriptions"
        if category == "digest":
            sql += " WHERE digest = 1 AND system = 1"
        elif category == "digest-clips":
            sql += " WHERE digest = 1 AND system = 0"
        elif category in SYSTEM_CATEGORIES:
            sql += " WHERE system = 1"
        rows = self._conn.execute(sql)
        return [PushSubscription(r["endpoint"], r["p256dh"], r["auth"]) for r in rows]

    def push_prefs(self, endpoint: str) -> dict[str, bool] | None:
        """Preferences of one phone (by its push endpoint); None if not subscribed."""
        row = self._conn.execute(
            "SELECT digest, system FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
        ).fetchone()
        return (
            None if row is None else {"digest": bool(row["digest"]), "system": bool(row["system"])}
        )

    def set_push_system(self, endpoint: str, wanted: bool) -> bool:
        cur = self._conn.execute(
            "UPDATE push_subscriptions SET system = ? WHERE endpoint = ?", (int(wanted), endpoint)
        )
        return cur.rowcount > 0

    def set_push_digest(self, endpoint: str, wanted: bool) -> bool:
        cur = self._conn.execute(
            "UPDATE push_subscriptions SET digest = ? WHERE endpoint = ?", (int(wanted), endpoint)
        )
        return cur.rowcount > 0

    # --- web queries -----------------------------------------------------------------

    _VIEW_SQL = (
        "SELECT c.id, c.camera, c.recorded_at_utc, c.duration_s, c.thumb_path,"
        " d.summary, d.description_json, d.throttled, d.notify, d.notify_reasons,"
        " d.backend, d.provider, d.model, COALESCE(d.cost_usd, 0) AS cost_usd, d.chain_path"
        " FROM clips c LEFT JOIN descriptions d ON d.id ="
        " (SELECT MAX(id) FROM descriptions WHERE clip_id = c.id)"
    )

    @staticmethod
    def _view(row: sqlite3.Row) -> ClipView:
        return ClipView(
            id=row["id"],
            camera=row["camera"],
            recorded_at_utc=from_iso(row["recorded_at_utc"]),
            duration_s=row["duration_s"],
            has_thumb=bool(row["thumb_path"]),
            summary=row["summary"],
            description=json.loads(row["description_json"]) if row["description_json"] else None,
            throttled=bool(row["throttled"]),
            notified=bool(row["notify"]),
            notify_reasons=tuple(r for r in (row["notify_reasons"] or "").split(";") if r),
            backend=row["backend"],
            provider=row["provider"],
            model=row["model"],
            cost_usd=float(row["cost_usd"]),
            chain_path=row["chain_path"],
        )

    def clip_views(
        self,
        start_utc: datetime,
        end_utc: datetime,
        camera: str | None = None,
        limit: int = 500,
    ) -> list[ClipView]:
        """Clips recorded in [start, end), newest first."""
        sql = self._VIEW_SQL + " WHERE c.recorded_at_utc >= ? AND c.recorded_at_utc < ?"
        params: list[Any] = [to_iso(start_utc), to_iso(end_utc)]
        if camera:
            sql += " AND c.camera = ?"
            params.append(camera)
        sql += " ORDER BY c.recorded_at_utc DESC, c.id DESC LIMIT ?"
        params.append(limit)
        return [self._view(row) for row in self._conn.execute(sql, params)]

    def search_clips(
        self, terms: Sequence[str], camera: str | None = None, limit: int = 100
    ) -> list[ClipView]:
        """Clips whose latest description (or camera name) contains every term, ignoring
        case and accents; newest first."""
        sql = self._VIEW_SQL + " WHERE d.summary IS NOT NULL"
        params: list[Any] = []
        for term in terms:
            escaped = fold(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sql += " AND fold(d.summary || ' ' || COALESCE(c.camera, '')) LIKE ? ESCAPE '\\'"
            params.append(f"%{escaped}%")
        if camera:
            sql += " AND c.camera = ?"
            params.append(camera)
        sql += " ORDER BY c.recorded_at_utc DESC, c.id DESC LIMIT ?"
        params.append(limit)
        return [self._view(row) for row in self._conn.execute(sql, params)]

    def latest_chain_steps(self, clip_id: int) -> list[dict[str, Any]] | None:
        """The steps of the clip's latest analysis; None when not recorded (older ones)."""
        row = self._conn.execute(
            "SELECT chain_steps FROM descriptions WHERE clip_id = ? ORDER BY id DESC LIMIT 1",
            (clip_id,),
        ).fetchone()
        if row is None or not row["chain_steps"]:
            return None
        try:
            steps = json.loads(row["chain_steps"])
        except ValueError:
            return None
        return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else None

    def clip_view(self, clip_id: int) -> ClipView | None:
        row = self._conn.execute(self._VIEW_SQL + " WHERE c.id = ?", (clip_id,)).fetchone()
        return None if row is None else self._view(row)

    def cameras(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT DISTINCT camera FROM clips WHERE camera IS NOT NULL ORDER BY camera"
        )
        return [str(r["camera"]) for r in rows]

    def media_paths(self, clip_id: int) -> tuple[Path, Path | None] | None:
        row = self._conn.execute(
            "SELECT archive_path, thumb_path FROM clips WHERE id = ?", (clip_id,)
        ).fetchone()
        if row is None:
            return None
        thumb = Path(row["thumb_path"]) if row["thumb_path"] else None
        return Path(row["archive_path"]), thumb
