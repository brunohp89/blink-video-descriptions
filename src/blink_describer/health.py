"""Health checks for failures that would otherwise stay silent (run by the worker).

Each problem is pushed once when it appears and once more when it clears:

* ``ai``: describe jobs keep failing for ``health.ai_failing_min`` and no clip got a
  description meanwhile (Gemini key revoked, model retired, quota, PC model broken);
* ``ingest``: the drive has not been scanned successfully for 10 minutes while the
  pipeline runs (image unreadable, mount errors);
* ``no_clips``: no new clip on the drive for ``health.no_clips_hours`` (Sync Module
  offline, camera batteries, drive not written);
* ``watchdog``: the watchdog timer has been inactive for an hour;
* ``pi_*``: the Raspberry Pi itself (``pihealth.py``): under-voltage, heat, memory,
  read-only or failing disks, SD card full; the snapshot is kept in ``pi_status``;
* ``backup``: no Drive backup succeeded for ``backup.alert_after_days`` (only with a
  ``backup:`` section).

The current problems are kept in the ``health_problems`` setting: the watchdog reports
them to the external heartbeat (healthchecks.io) and the daily digest lists them.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from blink_describer.config import AppConfig
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.pihealth import PI_TITLES, PiStatus, StatusReader, pi_problems
from blink_describer.storage import Database, from_iso, to_iso

logger = logging.getLogger(__name__)

PROBLEMS_KEY = "health_problems"
INGEST_OK_KEY = "ingest_ok_at"
BACKUP_OK_KEY = "backup_ok_at"  # written by blink_describer.backup
PI_STATUS_KEY = "pi_status"
PI_TEMPS_KEY = "pi_temps"  # [[iso, °C], ...] of the last 24 h, one sample per check
CHECK_EVERY = timedelta(minutes=5)
INGEST_STALE = timedelta(minutes=10)
WATCHDOG_GRACE = timedelta(hours=1)


def unit_active(unit: str) -> bool:
    result = subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=15, check=False)
    return result.returncode == 0


def current_problems(db: Database) -> dict[str, str]:
    """Problems recorded by the last health check (key -> Italian description)."""
    try:
        data = json.loads(db.get_setting(PROBLEMS_KEY) or "{}")
    except ValueError:
        return {}
    return {k: str(v.get("text", k)) for k, v in data.items() if isinstance(v, dict)}


class HealthMonitor:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        notifiers: Sequence[Notifier],
        now: Callable[[], datetime],
        is_active: Callable[[str], bool] = unit_active,
        started_at: datetime | None = None,
        pi_status: StatusReader | None = None,
    ) -> None:
        self._config = config
        self._db = db
        self._notifiers = list(notifiers)
        self._now = now
        self._is_active = is_active
        self._started = started_at or now()
        self._last_check: datetime | None = None
        self._pi_status = pi_status if config.health.pi_checks else None

    # --- detection -------------------------------------------------------------------

    def detect(self) -> dict[str, tuple[str, timedelta]]:
        """Problems now: key -> (text, how long it must last before alerting)."""
        cfg = self._config.health
        now = self._now()
        found: dict[str, tuple[str, timedelta]] = {}

        ai_window = timedelta(minutes=cfg.ai_failing_min)
        error = self._db.failing_describe_error(now - ai_window)
        if error is not None and self._db.descriptions_since(now - ai_window) == 0:
            found["ai"] = (
                f"Analisi AI ferma da oltre {cfg.ai_failing_min} min: {error[:160]}",
                timedelta(0),
            )

        ok_at = self._db.get_setting(INGEST_OK_KEY)
        last_ok = from_iso(ok_at) if ok_at else self._started
        if now - last_ok > INGEST_STALE and now - self._started > INGEST_STALE:
            found["ingest"] = (
                f"La chiavetta del Sync Module non viene letta dalle {_hm(last_ok, self)}.",
                timedelta(0),
            )

        last_clip = self._db.last_seen_on_image()
        no_clips = timedelta(hours=cfg.no_clips_hours)
        if last_clip is not None and now - last_clip > no_clips:
            found["no_clips"] = (
                f"Nessuna clip nuova da oltre {cfg.no_clips_hours} ore: controlla Sync "
                "Module, telecamere (batterie) e app Blink.",
                timedelta(0),
            )

        if not self._is_active("blink-watchdog.timer"):
            found["watchdog"] = (
                "Il watchdog è fermo: niente ripristino automatico né avvisi di sistema "
                "fermo. Riattivalo con: sudo systemctl start blink-watchdog.timer",
                WATCHDOG_GRACE,
            )
        if self._pi_status is not None:
            try:
                status = self._pi_status()
            except Exception:  # a broken reading must not stop the other checks
                logger.exception("reading the Pi status failed")
            else:
                self._track_temperature(status, now)
                data = {**status.to_dict(), "at": to_iso(now)}
                self._db.set_setting(PI_STATUS_KEY, json.dumps(data))
                found.update(pi_problems(status, cfg))

        backup = self._config.backup
        if backup is not None:
            ok_raw = self._db.get_setting(BACKUP_OK_KEY)
            last_backup = from_iso(ok_raw) if ok_raw else self._started
            if now - last_backup > timedelta(days=backup.alert_after_days):
                since = (
                    f"dal {last_backup.astimezone(self._config.tz):%d/%m}"
                    if ok_raw
                    else "da quando il servizio è partito"
                )
                found["backup"] = (
                    f"Nessun backup su Google Drive riuscito {since}: vedi Diagnostica e "
                    "journalctl -u blink-backup.",
                    timedelta(0),
                )
        return found

    def _track_temperature(self, status: PiStatus, now: datetime) -> None:
        """Keep 24 h of samples and put their min and max in the snapshot."""
        try:
            raw = json.loads(self._db.get_setting(PI_TEMPS_KEY) or "[]")
            samples = [(str(t), float(v)) for t, v in raw] if isinstance(raw, list) else []
        except (ValueError, TypeError):
            samples = []
        cutoff = now - timedelta(hours=24)
        samples = [(t, v) for t, v in samples if from_iso(t) >= cutoff]
        if status.temp_c is not None:
            samples.append((to_iso(now), status.temp_c))
        self._db.set_setting(PI_TEMPS_KEY, json.dumps(samples))
        if samples:
            values = [v for _, v in samples]
            status.temp_min_24h, status.temp_max_24h = min(values), max(values)

    # --- alerts ----------------------------------------------------------------------

    def check(self) -> None:
        now = self._now()
        if self._last_check is not None and now - self._last_check < CHECK_EVERY:
            return
        self._last_check = now
        stored: dict[str, dict[str, object]] = {}
        try:
            raw = json.loads(self._db.get_setting(PROBLEMS_KEY) or "{}")
            stored = raw if isinstance(raw, dict) else {}
        except ValueError:
            stored = {}
        found = self.detect()
        for key, (text, grace) in found.items():
            entry = stored.get(key) or {"since": to_iso(now), "alerted": False}
            entry["text"] = text
            since = from_iso(str(entry["since"]))
            alert = Notification(
                "Problema: " + _TITLES[key], text, priority=4, tags=("warning",), category="health"
            )
            if not entry.get("alerted") and now - since >= grace and self._send(alert):
                entry["alerted"] = True
            stored[key] = entry
        for key in [k for k in stored if k not in found]:
            entry = stored.pop(key)
            if entry.get("alerted"):
                self._send(
                    Notification(
                        "Risolto: " + _TITLES.get(key, key),
                        "Tutto di nuovo regolare.",
                        priority=2,
                        tags=("white_check_mark",),
                        category="health",
                    )
                )
        self._db.set_setting(PROBLEMS_KEY, json.dumps(stored))

    def _send(self, notification: Notification) -> bool:
        delivered = False
        for notifier in self._notifiers:
            try:
                notifier.send(notification)
                delivered = True
            except NotifyError as exc:
                logger.warning("health alert via %s failed: %s", notifier.channel, exc)
        if delivered:
            logger.warning("%s: %s", notification.title, notification.message)
        return delivered


_TITLES = {
    "ai": "analisi AI ferma",
    "ingest": "chiavetta non letta",
    "no_clips": "nessuna clip nuova",
    "watchdog": "watchdog fermo",
    "backup": "backup fermo",
    **PI_TITLES,
}


def _hm(moment: datetime, monitor: HealthMonitor) -> str:
    return moment.astimezone(monitor._config.tz).strftime("%H:%M")
