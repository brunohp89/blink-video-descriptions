"""Daily encrypted backup to Google Drive, run by blink-backup.timer.

What goes (see ``BackupConfig``):

1. a snapshot in ``<remote>snapshots/<YYYY-MM-DD>/``:
   ``files.tar.gz`` (config.yaml, .env, web.env, the cloudflared unit with its token,
   the installed systemd units, fstab, boot config, Wi-Fi...) and ``db.sqlite.gz``
   (a consistent copy taken with SQLite's online backup, safe while the services run);
2. the clips of the last ``clip_days`` days, mirrored to ``<remote>clips/YYYY/MM/DD/``.

Snapshots older than ``keep_days`` and clip days older than ``clip_days`` are removed
from Drive (never from the SSD). The remote should be an rclone crypt remote, so Google
only stores encrypted data. The secrets are staged in a root-only folder and deleted
right after the upload. The outcome is kept in the ``backup_last`` setting (shown in
Diagnostica); the health monitor alerts when no backup succeeded for
``alert_after_days``. Setup and restore: docs/BACKUP.md.

    sudo /opt/blink-describer/.venv/bin/python -m blink_describer.backup
"""

from __future__ import annotations

import argparse
import glob
import gzip
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from blink_describer.config import AppConfig, BackupConfig
from blink_describer.storage import Database, to_iso, utc_now

logger = logging.getLogger("blink_describer.backup")

SETTING = "backup_last"
OK_KEY = "backup_ok_at"


class BackupError(RuntimeError):
    pass


Runner = Callable[[Sequence[str]], str]


def run_rclone(args: Sequence[str]) -> str:
    """Run rclone and return its output; BackupError with the last error line on failure."""
    result = subprocess.run(list(args), capture_output=True, text=True, timeout=4 * 3600)
    if result.returncode != 0:
        lines = [line for line in result.stderr.strip().splitlines() if line.strip()]
        raise BackupError(f"{' '.join(args[:2])}: {lines[-1] if lines else result.returncode}")
    return result.stdout


@dataclass
class BackupResult:
    at: str
    status: str = "failed"  # done | partial (no clips) | failed
    message: str = ""
    snapshot: str = ""
    files: int = 0
    missing: list[str] = field(default_factory=list)
    db_mb: float = 0.0
    clip_days: int = 0
    removed_snapshots: int = 0
    removed_clip_days: int = 0
    duration_s: float = 0.0


def expand(patterns: Sequence[str]) -> tuple[list[Path], list[str]]:
    """Existing files and folders for the configured paths (globs allowed), and misses."""
    found: list[Path] = []
    missing: list[str] = []
    for pattern in patterns:
        matches = sorted(glob.glob(pattern))  # noqa: PTH207 (absolute patterns)
        if not matches:
            missing.append(pattern)
        found.extend(Path(m) for m in matches)
    return found, missing


def write_files_archive(paths: Sequence[Path], target: Path) -> int:
    """A tar.gz with the given files and folders, stored with their absolute path
    (without the leading /) and their owner and mode. Returns the number of files."""
    count = 0
    with tarfile.open(target, "w:gz") as tar:
        for path in paths:
            tar.add(path, arcname=str(path).lstrip("/"), recursive=True)
            count += sum(1 for p in path.rglob("*") if p.is_file()) if path.is_dir() else 1
    return count


def write_db_copy(db_path: Path, target: Path) -> int:
    """A gzipped, consistent copy of the SQLite database (online backup API)."""
    plain = target.with_suffix("")
    source = sqlite3.connect(db_path, timeout=60)
    try:
        copy = sqlite3.connect(plain)
        try:
            source.backup(copy)
        finally:
            copy.close()
    finally:
        source.close()
    with plain.open("rb") as src, gzip.open(target, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    plain.unlink()
    return target.stat().st_size


def clip_day_patterns(today: date, days: int) -> list[str]:
    """rclone include filters for the archive folders (YYYY/MM/DD) of the last days."""
    return [f"/{today - timedelta(days=n):%Y/%m/%d}/**" for n in range(days)]


class Backup:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        runner: Runner = run_rclone,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        if config.backup is None:
            raise ValueError("no backup section in config.yaml")
        self._config = config
        self._cfg: BackupConfig = config.backup
        self._db = db
        self._run = runner
        self._now = now

    def _rclone(self, *args: str) -> str:
        cmd = [self._cfg.rclone, *args]
        if self._cfg.bwlimit and args[0] in ("copy", "copyto"):
            cmd += ["--bwlimit", self._cfg.bwlimit]
        return self._run(cmd)

    def run(self) -> BackupResult:
        started = time.monotonic()
        now = self._now()
        today = now.astimezone(ZoneInfo(self._config.timezone)).date()
        result = BackupResult(at=to_iso(now), snapshot=today.isoformat())
        staging = self._cfg.staging_dir / "current"
        try:
            self._prepare(staging)
            self._snapshot(staging, today, result)
            self._prune_snapshots(today, result)
            clips_skipped = self._clips(today, result)
            result.status = "partial" if clips_skipped else "done"
            result.message = clips_skipped or ""
            self._db.set_setting(OK_KEY, to_iso(now))
        except (BackupError, OSError, sqlite3.Error, tarfile.TarError) as exc:
            result.status = "failed"
            result.message = str(exc)[:300]
            logger.error("backup failed: %s", exc)
        finally:
            shutil.rmtree(staging, ignore_errors=True)  # never leave the secrets around
        result.duration_s = round(time.monotonic() - started, 1)
        self._db.set_setting(SETTING, json.dumps(asdict(result)))
        logger.info("backup %s: %s", result.status, asdict(result))
        return result

    def _prepare(self, staging: Path) -> None:
        self._cfg.staging_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._cfg.staging_dir.chmod(0o700)
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(mode=0o700)

    def _snapshot(self, staging: Path, today: date, result: BackupResult) -> None:
        paths, result.missing = expand(self._cfg.files)
        if result.missing:
            logger.warning("not found, skipped: %s", ", ".join(result.missing))
        old_umask = os.umask(0o077)
        try:
            result.files = write_files_archive(paths, staging / "files.tar.gz")
            size = write_db_copy(self._config.paths.db_path, staging / "db.sqlite.gz")
        finally:
            os.umask(old_umask)
        result.db_mb = round(size / 1e6, 1)
        self._rclone("copy", str(staging), f"{self._cfg.remote}snapshots/{today.isoformat()}")

    def _prune_snapshots(self, today: date, result: BackupResult) -> None:
        cutoff = today - timedelta(days=self._cfg.keep_days)
        listing = self._rclone("lsf", "--dirs-only", f"{self._cfg.remote}snapshots")
        for name in (line.strip().rstrip("/") for line in listing.splitlines()):
            try:
                day = date.fromisoformat(name)
            except ValueError:
                continue
            if day < cutoff:
                self._rclone("purge", f"{self._cfg.remote}snapshots/{name}")
                result.removed_snapshots += 1

    def _clips(self, today: date, result: BackupResult) -> str | None:
        """Mirror the recent clip days; the reason when clips were skipped."""
        days = self._cfg.clip_days
        if days == 0:
            return None
        free = self._free_gb()
        if free is not None and free < self._cfg.min_free_gb:
            return f"clip non copiate: su Drive restano {free:.1f} GB"
        include: list[str] = []
        for pattern in clip_day_patterns(today, days):
            include += ["--include", pattern]
        archive = self._config.paths.archive_dir
        self._rclone("copy", str(archive), f"{self._cfg.remote}clips", *include)
        result.clip_days = days
        cutoff = today - timedelta(days=days)
        listing = self._rclone(
            "lsf", "--dirs-only", "-R", "--max-depth", "3", f"{self._cfg.remote}clips"
        )
        for line in listing.splitlines():
            parts = line.strip().rstrip("/").split("/")
            if len(parts) != 3:
                continue
            try:
                day = date(int(parts[0]), int(parts[1]), int(parts[2]))
            except ValueError:
                continue
            if day < cutoff:
                self._rclone("purge", f"{self._cfg.remote}clips/{line.strip().rstrip('/')}")
                result.removed_clip_days += 1
        if result.removed_clip_days:
            self._rclone("rmdirs", "--leave-root", f"{self._cfg.remote}clips")
        return None

    def _free_gb(self) -> float | None:
        try:
            about = json.loads(self._rclone("about", "--json", self._cfg.remote))
        except (BackupError, ValueError):
            return None  # not every remote reports it: do not block the backup
        free = about.get("free") if isinstance(about, dict) else None
        return free / 1e9 if isinstance(free, int | float) else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.backup")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if os.geteuid() != 0:
        print("Run it with sudo (it reads the secrets).", file=sys.stderr)
        return 2

    from blink_describer.config import ConfigError, load_config

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2
    if config.backup is None:
        logger.error("add a backup: section to config.yaml (see docs/BACKUP.md)")
        return 2
    db = Database(config.paths.db_path)
    try:
        result = Backup(config, db).run()
    finally:
        db.close()
    print(f"{result.status}: {result.message or 'ok'}")
    return 1 if result.status == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
