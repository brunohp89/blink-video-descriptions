"""Ingest: find new clips in the gadget image, archive them and queue their description.

Every ``interval_s`` the image is mounted read-only, new ``.mp4`` files are tracked in
the ledger, and a clip is archived once its size and mtime have been stable for
``stable_scans`` scans and ``ffprobe`` can read it. While a clip waits for that, the
next scan comes after ``settle_s`` instead, so a clip is archived seconds after the
Sync Module wrote it.

Recording time: the camera's clock, written in the file name, can drift by minutes a
day; the Sync Module's write time (the file's mtime) follows network time. When the
two disagree by more than ``CLOCK_TOLERANCE`` for a clip written just now, the clip's
start is taken as its write time minus its duration. Archived clips go to
``<data_dir>/clips/YYYY/MM/DD/`` (local date) with a SHA-256 checksum, and a
``describe`` job is queued unless the clip is older than ``describe_max_age_h``.
Nothing is ever written to the image.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.clips import parse_clip_path
from blink_describer.config import AppConfig
from blink_describer.ingest.image import (
    ImageClip,
    ImageError,
    image_lock,
    list_clips,
    mounted_read_only,
)
from blink_describer.media import MediaError, probe
from blink_describer.storage import Database, utc_now

logger = logging.getLogger(__name__)

MountFactory = Callable[[], AbstractContextManager[Path]]
_CHUNK = 1024 * 1024
# A camera clock further off than this from the Sync Module's write time is not used.
CLOCK_TOLERANCE = timedelta(minutes=2)
# The write time is trusted only for a clip written this recently (seen as it arrives);
# for older files (backlog after downtime) the name stays the reference.
_FRESH_WRITE = timedelta(minutes=30)


@dataclass(frozen=True)
class ScanResult:
    seen: int
    archived: int
    queued: int
    pending: int = 0  # clips seen but not stable yet: scan again soon


def recording_start(
    name_time: datetime | None, written: datetime, duration_s: float, now: datetime
) -> tuple[datetime, float | None]:
    """When the clip started, and how far off the camera clock is (None: not checked).

    ``written`` is the Sync Module's write time, a second or two after the clip ended.
    """
    from_write = written - timedelta(seconds=duration_s)
    if name_time is None:
        return from_write, None
    if not timedelta(minutes=-1) <= now - written <= _FRESH_WRITE:
        return name_time, None
    offset = (name_time - from_write).total_seconds()
    if abs(offset) > CLOCK_TOLERANCE.total_seconds():
        return from_write, offset
    return name_time, offset


def _copy_with_hash(source: Path, target: Path) -> str:
    """Copy ``source`` to ``target`` (via a temp file), keep mtime, return SHA-256."""
    digest = hashlib.sha256()
    tmp = target.with_name(target.name + ".part")
    tmp.unlink(missing_ok=True)  # a stale part file, or a planted symlink: never follow it
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with source.open("rb") as src, os.fdopen(fd, "wb") as dst:
        while chunk := src.read(_CHUNK):
            digest.update(chunk)
            dst.write(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    stat = source.stat()
    os.utime(tmp, (stat.st_atime, stat.st_mtime))
    if tmp.stat().st_size != stat.st_size:
        tmp.unlink()
        raise OSError(f"size mismatch copying {source}")
    tmp.replace(target)
    return digest.hexdigest()


def _archive_target(archive_dir: Path, local_day: datetime, name: str) -> Path:
    folder = archive_dir / f"{local_day:%Y}" / f"{local_day:%m}" / f"{local_day:%d}"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    stem, suffix = target.stem, target.suffix
    n = 2
    while target.exists():  # same name already archived (e.g. a re-used sequence number)
        target = folder / f"{stem}__{n}{suffix}"
        n += 1
    return target


class IngestService:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        mount: MountFactory | None = None,
        now: Callable[[], datetime] = utc_now,
        lock: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None:
        self._config = config
        self._db = db
        self._mount: MountFactory = mount or (lambda: mounted_read_only(config.paths.image))
        self._lock = lock or (lambda: image_lock(config.paths.image))
        self._now = now
        self._last_ok: datetime | None = None

    def scan_once(self) -> ScanResult:
        with self._lock() as held:
            if not held:  # the weekly cleanup has the image: skip this scan
                logger.info("image busy (cleanup running): scan skipped")
                return ScanResult(seen=0, archived=0, queued=0)
            result = self._scan()
        now = self._now()
        if self._last_ok is None or now - self._last_ok >= timedelta(minutes=1):
            self._db.set_setting("ingest_ok_at", now.isoformat())  # read by the health check
            self._last_ok = now
        return result

    def _scan(self) -> ScanResult:
        archived = queued = pending = 0
        with self._mount() as root:
            self._record_usage(root)
            clips = list_clips(root)
            now = self._now()
            for clip in clips:
                entry = self._db.ledger_observe(
                    str(clip.rel_path), clip.size_bytes, clip.mtime, now
                )
                if entry.archived:
                    continue
                if entry.stable_count < self._config.ingest.stable_scans:
                    pending += 1
                    continue
                result = self._archive(root, clip, now)
                if result is None:
                    continue
                archived += 1
                queued += int(result)
        return ScanResult(seen=len(clips), archived=archived, queued=queued, pending=pending)

    def _record_usage(self, root: Path) -> None:
        """Remember how full the Sync Module's drive is (alerts, Diagnostica)."""
        try:
            stat = os.statvfs(root)
        except OSError:
            return
        total = stat.f_blocks * stat.f_frsize
        free = stat.f_bavail * stat.f_frsize
        if total > 0:
            self._db.set_setting(
                "image_usage",
                json.dumps({"used": total - free, "total": total, "at": self._now().isoformat()}),
            )

    def _archive(self, root: Path, clip: ImageClip, now: datetime) -> bool | None:
        """Archive one ready clip. Returns whether it was queued, None if not ready."""
        source = root / Path(*clip.rel_path.parts)
        try:
            info = probe(source)
        except MediaError as exc:
            logger.info("not readable yet, retrying next scan: %s (%s)", clip.rel_path, exc)
            return None

        name = parse_clip_path(Path(*clip.rel_path.parts))
        written = datetime.fromtimestamp(clip.mtime, UTC)
        recorded, clock_offset = recording_start(
            name.recorded_at_utc, written, info.duration_s, now
        )
        if recorded != name.recorded_at_utc and clock_offset is not None:
            logger.warning(
                "%s: camera clock off by %+.0f s, using the Sync Module's write time",
                clip.rel_path.name,
                clock_offset,
            )
        local = recorded.astimezone(self._config.tz)
        target = _archive_target(self._config.paths.archive_dir, local, clip.rel_path.name)
        sha256 = _copy_with_hash(source, target)
        clip_id = self._db.add_clip(
            camera=name.camera,
            recorded_at_utc=recorded,
            duration_s=info.duration_s,
            rel_path=str(clip.rel_path),
            archive_path=target,
            size_bytes=clip.size_bytes,
            sha256=sha256,
            source="gadget",
            now=now,
        )
        age = now - recorded
        if age > timedelta(hours=self._config.ingest.describe_max_age_h):
            logger.info("archived %s (old clip, not described)", target)
            return False
        self._db.enqueue(clip_id, "describe", now)
        logger.info(
            "archived %s (%s, %.1f s, %.0f s after recording, %.0f s after writing, "
            "camera clock %s)",
            target,
            name.camera or "unknown camera",
            info.duration_s,
            age.total_seconds(),
            (now - written).total_seconds(),
            "unchecked" if clock_offset is None else f"{clock_offset:+.0f} s",
        )
        return True

    def run(self, stop: Callable[[], bool]) -> None:
        """Scan until ``stop()`` returns True. Mount errors are logged and retried."""
        cfg = self._config.ingest
        logger.info(
            "ingest started: %s every %.0f s (%.0f s while a clip settles)",
            self._config.paths.image,
            cfg.interval_s,
            cfg.settle_s,
        )
        while not stop():
            wait = cfg.interval_s
            try:
                if self.scan_once().pending:
                    wait = min(cfg.settle_s, cfg.interval_s)
            except (ImageError, OSError) as exc:
                logger.error("scan failed: %s", exc)
            _sleep_until(stop, wait)


def _sleep_until(stop: Callable[[], bool], seconds: float) -> None:
    import time

    deadline = time.monotonic() + seconds
    while not stop() and time.monotonic() < deadline:
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
