"""Weekly cleanup of the Sync Module's drive (the gadget image), run by blink-cleanup.timer.

Deletes from the image the clips older than ``storage.keep_days`` that are already in
the SSD archive (same path and size in the ingest ledger). The archive is never
touched. The image may only be written while the SM2 cannot see it, so:

1. wait for a quiet moment (no new clip for ``quiet_min``, at most ``max_wait_min``);
2. take the image lock (no ingest scan can run) and list the candidates read-only;
3. stop the watchdog timer (it would restart the gadget) and unbind the gadget;
4. mount read-write, delete, sync, unmount, check the exFAT volume (``fsck.exfat -n``);
5. always bring the gadget and the watchdog back, also on errors
   (``blink-cleanup.service`` has an ``ExecStopPost`` safety net for crashes).

The SM2 sees the drive "removed" for the few seconds of step 4; clips recorded in that
window are lost, hence the quiet moment at night. A push alert goes out only if
something fails; the outcome of every run is shown in the Diagnostica tab.

    sudo /opt/blink-describer/.venv/bin/python -m blink_describer.cleanup --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Protocol

from blink_describer.clips import parse_clip_path
from blink_describer.config import AppConfig
from blink_describer.ingest.image import (
    ImageClip,
    attached,
    image_lock,
    list_clips,
    mounted_read_only,
    mounted_read_write,
)
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import Database, utc_now

logger = logging.getLogger("blink_describer.cleanup")

SETTING = "cleanup_last"
GADGET = "blink-gadget.service"
WATCHDOG = "blink-watchdog.timer"


class Systemd(Protocol):
    def stop(self, unit: str) -> None: ...

    def start(self, unit: str) -> None: ...


class Systemctl:
    def _run(self, action: str, unit: str) -> None:
        result = subprocess.run(
            ["systemctl", action, unit], capture_output=True, text=True, timeout=120, check=False
        )
        if result.returncode != 0:
            raise RuntimeError(f"systemctl {action} {unit}: {result.stderr.strip()}")

    def stop(self, unit: str) -> None:
        self._run("stop", unit)

    def start(self, unit: str) -> None:
        self._run("start", unit)


def fsck_exfat(device: Path) -> tuple[bool, str]:
    """Read-only check of the exFAT volume: (clean, last output line)."""
    result = subprocess.run(
        ["fsck.exfat", "-n", str(device)], capture_output=True, text=True, timeout=300, check=False
    )
    lines = (result.stdout + result.stderr).strip().splitlines()
    return result.returncode == 0, lines[-1] if lines else ""


def _copy_ok(copy: Path, size: int, archive_dir: Path) -> bool:
    """The archive copy really exists, inside the archive, with the same size (the
    database is shared with the web app, so its paths are not trusted blindly)."""
    try:
        resolved = copy.resolve()
        return resolved.is_relative_to(archive_dir) and resolved.stat().st_size == size
    except OSError:
        return False


def gadget_bound() -> bool:
    from blink_describer.gadget.configfs import status

    return status().bound


@dataclass
class CleanupResult:
    status: str  # nothing | dry-run | done | skipped | failed
    at: str
    deleted: int = 0
    freed_bytes: int = 0
    kept: int = 0  # old clips left because they are not in the archive
    gadget_down_s: float = 0.0
    fsck_ok: bool | None = None
    message: str = ""
    files: list[str] = field(default_factory=list)  # dry run: what would be deleted


class Cleanup:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        systemd: Systemd,
        notifiers: Sequence[Notifier] = (),
        now: Callable[[], datetime] = utc_now,
        sleep: Callable[[float], None] = time.sleep,
        mount_ro: Callable[[Path], AbstractContextManager[Path]] = mounted_read_only,
        mount_rw: Callable[[Path], AbstractContextManager[Path]] = mounted_read_write,
        lock: Callable[[Path, float], AbstractContextManager[bool]] = image_lock,
        fsck: Callable[[Path], tuple[bool, str]] | None = None,
        is_bound: Callable[[], bool] = gadget_bound,
    ) -> None:
        self._config = config
        self._db = db
        self._systemd = systemd
        self._notifiers = list(notifiers)
        self._now = now
        self._sleep = sleep
        self._mount_ro = mount_ro
        self._mount_rw = mount_rw
        self._lock = lock
        self._fsck = fsck or self._fsck_image
        self._is_bound = is_bound
        self._image = config.paths.image

    # --- selection -----------------------------------------------------------------

    def candidates(self, root: Path) -> tuple[list[ImageClip], int]:
        """Clips older than keep_days that are safely archived; and how many old ones
        are kept because they are not."""
        cutoff = self._now() - timedelta(days=self._config.storage.keep_days)
        archived = self._db.archived_ledger()
        archive_dir = self._config.paths.archive_dir.resolve()
        chosen: list[ImageClip] = []
        kept = 0
        for clip in list_clips(root):
            recorded = parse_clip_path(Path(*clip.rel_path.parts)).recorded_at_utc
            when = recorded or datetime.fromtimestamp(clip.mtime, UTC)
            if when >= cutoff:
                continue
            entry = archived.get(str(clip.rel_path))
            if (
                entry is not None
                and entry[0] == clip.size_bytes
                and _copy_ok(entry[1], clip.size_bytes, archive_dir)
            ):
                chosen.append(clip)
            else:
                kept += 1
        return chosen, kept

    # --- run -----------------------------------------------------------------------

    def wait_quiet(self) -> bool:
        storage = self._config.storage
        quiet = timedelta(minutes=storage.quiet_min)
        waited = 0.0
        while True:
            last = self._db.last_seen_on_image()
            if last is None or self._now() - last >= quiet:
                return True
            if waited >= storage.max_wait_min * 60:
                return False
            self._sleep(30.0)
            waited += 30.0

    def run(self, dry_run: bool = False) -> CleanupResult:
        result = CleanupResult(status="failed", at=self._now().isoformat())
        try:
            self._run(result, dry_run)
        except Exception as exc:  # report every failure, then re-raise nothing
            logger.exception("cleanup failed")
            result.status = "failed"
            result.message = f"{type(exc).__name__}: {exc}"
        if not dry_run:
            self._db.set_setting(SETTING, json.dumps({**asdict(result), "files": []}))
        if result.status == "failed" or result.fsck_ok is False:
            self._alert(result)
        logger.info(
            "cleanup %s: %d deleted (%.0f MB), %d old not archived kept, gadget down %.1f s %s",
            result.status,
            result.deleted,
            result.freed_bytes / 1e6,
            result.kept,
            result.gadget_down_s,
            result.message,
        )
        return result

    def _run(self, result: CleanupResult, dry_run: bool) -> None:
        if not dry_run and not self.wait_quiet():
            result.status = "skipped"
            result.message = "clips kept arriving: try again next week"
            return
        with self._lock(self._image, 120.0) as held:
            if not held:
                raise RuntimeError("the image lock is held by another process")
            with self._mount_ro(self._image) as root:
                chosen, result.kept = self.candidates(root)
            if not chosen:
                result.status = "nothing"
                return
            if dry_run:
                result.status = "dry-run"
                result.files = [str(c.rel_path) for c in chosen]
                result.freed_bytes = sum(c.size_bytes for c in chosen)
                result.deleted = len(chosen)
                return
            self._delete(chosen, result)

    def _delete(self, chosen: Sequence[ImageClip], result: CleanupResult) -> None:
        self._systemd.stop(WATCHDOG)
        started = time.monotonic()
        try:
            self._systemd.stop(GADGET)
            if self._is_bound():
                raise RuntimeError("the gadget is still bound to the Sync Module: nothing deleted")
            with self._mount_rw(self._image) as root:
                for clip in chosen:
                    try:
                        (root / Path(*PurePosixPath(clip.rel_path).parts)).unlink()
                    except FileNotFoundError:
                        continue
                    result.deleted += 1
                    result.freed_bytes += clip.size_bytes
            result.fsck_ok, check = self._fsck(self._image)
            if not result.fsck_ok:
                result.message = f"fsck.exfat: {check}"
            result.status = "done"
        finally:
            try:
                self._systemd.start(GADGET)
            finally:
                result.gadget_down_s = round(time.monotonic() - started, 1)
                self._systemd.start(WATCHDOG)

    def _fsck_image(self, image: Path) -> tuple[bool, str]:
        with attached(image, read_only=True) as device:
            return fsck_exfat(device)

    # --- alerts ----------------------------------------------------------------------

    def _alert(self, result: CleanupResult) -> None:
        if result.status == "failed":
            notification = Notification(
                title="Pulizia della chiavetta non riuscita",
                message=f"{result.message[:200]}. Le clip vecchie restano sulla chiavetta; "
                "riprovo la settimana prossima.",
                priority=4,
                tags=("warning",),
                category="system",
            )
        else:
            notification = Notification(
                title="Pulizia: errori sulla chiavetta",
                message=f"{result.deleted} clip vecchie cancellate, ma il controllo ha trovato "
                f"errori ({result.message[:120]}). Se l'app Blink chiede di formattare "
                "l'unità USB, non farlo prima di averne parlato.",
                priority=5,
                tags=("rotating_light",),
                category="system",
            )
        for notifier in self._notifiers:
            try:
                notifier.send(notification)
            except NotifyError as exc:
                logger.warning("cleanup alert via %s failed: %s", notifier.channel, exc)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.cleanup")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--dry-run", action="store_true", help="only list what would go")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if os.geteuid() != 0:
        print("Run it with sudo (it mounts the gadget image).", file=sys.stderr)
        return 2

    from dotenv import load_dotenv

    from blink_describer.config import ConfigError, load_config
    from blink_describer.service import build_notifiers

    if args.env_file.is_file():
        load_dotenv(args.env_file)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        logger.error("%s", exc)
        return 2
    db = Database(config.paths.db_path)
    try:
        notifiers = [] if args.dry_run else build_notifiers(config)
        result = Cleanup(config, db, Systemctl(), notifiers).run(dry_run=args.dry_run)
    finally:
        db.close()
    if args.dry_run:
        for name in result.files:
            print(name)
        print(
            f"{result.deleted} clips older than {config.storage.keep_days} days would be "
            f"deleted ({result.freed_bytes / 1e6:.0f} MB); {result.kept} old clips are not "
            "in the archive and would be kept."
            if result.status == "dry-run"
            else f"nothing to delete ({result.kept} old clips not in the archive)"
        )
    return 1 if result.status == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
