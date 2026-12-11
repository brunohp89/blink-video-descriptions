"""Disk space: how full the SSD and the Sync Module's drive are, with push alerts.

The SSD usage is read directly; the drive (gadget image) usage is recorded by every
ingest scan in the ``image_usage`` setting, since only the ingest mounts the image.
Each alert is sent once when its threshold is crossed and re-armed when usage drops
5 points below it (e.g. after the weekly cleanup).
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from blink_describer.config import AppConfig
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import Database

logger = logging.getLogger(__name__)

CHECK_EVERY = timedelta(minutes=10)
REARM_POINTS = 5.0


@dataclass(frozen=True)
class Usage:
    used: int
    total: int
    at: datetime | None = None

    @property
    def percent(self) -> float:
        return 100.0 * self.used / self.total if self.total else 0.0

    @property
    def free(self) -> int:
        return self.total - self.used


def ssd_usage(path: Path) -> Usage | None:
    try:
        stat = shutil.disk_usage(path)
    except OSError:
        return None
    return Usage(used=stat.total - stat.free, total=stat.total)


def image_usage(db: Database) -> Usage | None:
    raw = db.get_setting("image_usage")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return Usage(int(data["used"]), int(data["total"]), datetime.fromisoformat(data["at"]))
    except (ValueError, KeyError, TypeError):
        return None


def gb(n: int) -> str:
    return f"{n / 1e9:.1f} GB"


class DiskMonitor:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        notifiers: Sequence[Notifier],
        ssd: Callable[[], Usage | None] | None = None,
    ) -> None:
        self._config = config
        self._db = db
        self._notifiers = list(notifiers)
        self._ssd = ssd or (lambda: ssd_usage(config.paths.data_dir))
        self._last_check: datetime | None = None

    def check(self, now: datetime) -> None:
        if self._last_check is not None and now - self._last_check < CHECK_EVERY:
            return
        self._last_check = now
        storage = self._config.storage
        ssd = self._ssd()
        if ssd is not None:
            self._threshold(
                "alert:ssd",
                ssd,
                storage.ssd_alert_percent,
                "Disco SSD quasi pieno",
                f"Usato {ssd.percent:.0f}% ({gb(ssd.free)} liberi). L'archivio delle clip "
                "non viene mai cancellato: va fatto spazio o va deciso cosa eliminare.",
            )
        image = image_usage(self._db)
        if image is not None:
            self._threshold(
                "alert:image",
                image,
                storage.image_alert_percent,
                "Chiavetta del Sync Module quasi piena",
                f"Usata al {image.percent:.0f}% ({gb(image.free)} liberi). La pulizia "
                "settimanale non basta: quando sarà piena il Sync Module non salverà clip.",
            )

    def _threshold(self, key: str, usage: Usage, limit: float, title: str, text: str) -> None:
        alerted = self._db.get_setting(key) is not None
        if usage.percent >= limit and not alerted:
            if self._send(
                Notification(
                    title=title, message=text, priority=4, tags=("floppy_disk",), category="system"
                )
            ):
                self._db.set_setting(key, "1")
                logger.warning("%s: %.0f%%", title, usage.percent)
        elif usage.percent < limit - REARM_POINTS and alerted:
            self._db.delete_setting(key)

    def _send(self, notification: Notification) -> bool:
        delivered = False
        for notifier in self._notifiers:
            try:
                notifier.send(notification)
                delivered = True
            except NotifyError as exc:
                logger.warning("disk alert via %s failed: %s", notifier.channel, exc)
        return delivered
