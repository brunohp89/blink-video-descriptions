"""Watchdog run by ``blink-watchdog.timer`` every 15 seconds (as root).

If the gadget, the pipeline or the web app is stopped (typically because the SSD
dropped out and systemd stopped everything that depends on it), it starts them again,
which also remounts the SSD once the disk is back, waits up to 25 s for them, and
tells the phones:

* "Sistema fermo" once, with what to do, if they are not back by then (so the alert
  comes about 30 s after the stop, 40 s at worst);
* "Sistema ripristinato" once everything runs again, with when it stopped and for how
  long (the clips recorded meanwhile are lost: the Sync Module had no drive).

Every run first checks the units with ``systemctl`` only; the config and the
notifiers are loaded only when there is something to do, to keep the 15 s timer cheap
on the Pi.

The push subscriptions live in the database on the SSD, so the watchdog keeps a copy
in its state file (``/var/lib/blink-watchdog``, root only) to warn while the SSD is
gone. Its own code, config and secrets are on the SD card.

    sudo /opt/blink-describer/.venv/bin/python -m blink_describer.watchdog
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import PushSubscription, from_iso, to_iso

if TYPE_CHECKING:  # heavy imports, loaded only when needed (see main)
    from blink_describer.config import AppConfig

logger = logging.getLogger("blink_describer.watchdog")

UNITS = ("blink-gadget.service", "blink-describer.service", "blink-web.service")
DEFAULT_STATE = Path("/var/lib/blink-watchdog/state.json")
REFRESH_EVERY = timedelta(minutes=10)  # copy of the push subscriptions
HEARTBEAT_EVERY = timedelta(minutes=5)
HEARTBEAT_ENV = "HEALTHCHECK_URL"


@dataclass(frozen=True)
class UnitStatus:
    unit: str
    state: str  # systemd ActiveState
    inactive_since: datetime | None

    @property
    def down(self) -> bool:
        # 'activating' (start or auto-restart in progress) is systemd's own business.
        return self.state in ("inactive", "failed")


class Systemd(Protocol):
    def status(self, unit: str) -> UnitStatus: ...

    def start(self, units: Sequence[str]) -> bool: ...


class Systemctl:
    def status(self, unit: str) -> UnitStatus:
        out = subprocess.run(
            [
                "systemctl", "show", "--timestamp=unix",
                "-p", "ActiveState", "-p", "InactiveEnterTimestamp", unit,
            ],
            capture_output=True, text=True, timeout=30, check=False,
        ).stdout  # fmt: skip
        values = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        stamp = values.get("InactiveEnterTimestamp", "")
        since = (
            datetime.fromtimestamp(int(stamp[1:]), UTC)
            if stamp.startswith("@") and stamp[1:].isdigit() and int(stamp[1:]) > 0
            else None
        )
        return UnitStatus(unit, values.get("ActiveState", "unknown"), since)

    def start(self, units: Sequence[str]) -> bool:
        # --no-block: a missing disk would hold the mount job for 90 s; the watchdog
        # polls the state instead and alerts on time.
        try:
            result = subprocess.run(
                ["systemctl", "start", "--no-block", *units],
                capture_output=True, text=True, timeout=30, check=False,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            logger.error("systemctl start timed out")
            return False
        if result.returncode != 0:
            logger.error("systemctl start failed: %s", result.stderr.strip()[:500])
        return result.returncode == 0


def mount_unit(path: Path) -> str:
    """systemd mount unit name of a simple path: /mnt/ssd -> mnt-ssd.mount."""
    return "-".join(part for part in path.parts if part != "/") + ".mount"


def mount_root(path: Path) -> Path:
    """The mount point configured for ``path``: its first ancestor below / that is a
    mount point now, else the top two levels (e.g. /mnt/ssd) when the disk is gone."""
    for candidate in [path, *path.parents]:
        if candidate != Path("/") and os.path.ismount(candidate):
            return candidate
    return Path(*path.parts[:3]) if len(path.parts) >= 3 else path


@dataclass
class WatchdogState:
    outage_start: str | None = None  # ISO UTC; set while an outage is not yet reported
    recovered_at: str | None = None
    mount_lost: bool = False
    down_alerted: bool = False
    subscriptions: list[dict[str, str]] = field(default_factory=list)
    refreshed_at: str | None = None  # last copy of the subscriptions
    last_ping: str | None = None  # last heartbeat to healthchecks.io

    @classmethod
    def load(cls, path: Path) -> WatchdogState:
        try:
            data = json.loads(path.read_text())
            return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self)))
        tmp.chmod(0o600)
        tmp.replace(path)

    def push_subscriptions(self) -> list[PushSubscription]:
        return [PushSubscription(s["endpoint"], s["p256dh"], s["auth"]) for s in self.subscriptions]


def read_subscriptions(db_path: Path) -> list[PushSubscription] | None:
    """Phones that want system alerts (all the watchdog sends), read-only: never creates
    the database. None if unreadable."""
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(push_subscriptions)")}
            # Not migrated yet (the pipeline adds the column): every phone, as before.
            where = " WHERE system = 1" if "system" in columns else ""
            rows = conn.execute("SELECT endpoint, p256dh, auth FROM push_subscriptions" + where)
            return [PushSubscription(*row) for row in rows]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("cannot read push subscriptions: %s", exc)
        return None


NotifierFactory = Callable[[Sequence[PushSubscription]], Sequence[Notifier]]


def build_notifiers(config: AppConfig) -> NotifierFactory:
    from blink_describer.notifiers.webpush import WebPushNotifier

    def factory(subscriptions: Sequence[PushSubscription]) -> Sequence[Notifier]:
        notifiers: list[Notifier] = []
        if config.web is not None and subscriptions:
            try:
                notifiers.append(WebPushNotifier(config.web, None, subscriptions=subscriptions))
            except NotifyError as exc:
                logger.error("web push unavailable: %s", exc)
        return notifiers

    return factory


class Watchdog:
    def __init__(
        self,
        config: AppConfig,
        systemd: Systemd,
        state_path: Path,
        notifiers: NotifierFactory,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        units: Sequence[str] = UNITS,
        mount: str | None = None,
        settle_s: float = 25.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._systemd = systemd
        self._state_path = state_path
        self._notifiers = notifiers
        self._now = now
        self._units = list(units)
        self._mount = mount or mount_unit(mount_root(config.paths.data_dir))
        self._settle_s = settle_s
        self._sleep = sleep
        web = config.web
        self._link = f"{web.base_url.rstrip('/')}/diagnostica" if web is not None else None

    def run_once(self) -> str:
        """One check. Returns 'ok', 'restored' or 'down'."""
        state = WatchdogState.load(self._state_path)
        now = self._now()
        down = [s for s in map(self._systemd.status, self._units) if s.down]
        if down:
            logger.warning("stopped: %s", ", ".join(s.unit for s in down))
            if state.outage_start is None:
                start = min((s.inactive_since or now for s in down), default=now)
                state.outage_start = to_iso(start)
            state.recovered_at = None
            state.mount_lost = state.mount_lost or self._systemd.status(self._mount).down
            down = self._start_and_wait()
            if down:
                if not state.down_alerted and self._send(state, self._down_message(state)):
                    state.down_alerted = True
                self._heartbeat(state, now, [self._down_message(state).message])
                state.save(self._state_path)
                return "down"
            logger.info("all services running again")

        fresh = read_subscriptions(self._config.paths.db_path)
        if fresh is not None:
            state.subscriptions = [asdict(s) for s in fresh]
            state.refreshed_at = to_iso(now)
        if state.outage_start is None:
            self._heartbeat(state, now, self._problems())
            state.save(self._state_path)
            return "ok"
        if state.recovered_at is None:
            self._count_outage(now)
        state.recovered_at = state.recovered_at or to_iso(now)
        if self._send(state, self._restored_message(state)):
            state = WatchdogState(
                subscriptions=state.subscriptions,
                refreshed_at=state.refreshed_at,
                last_ping=state.last_ping,
            )
        self._heartbeat(state, now, self._problems())
        state.save(self._state_path)
        return "restored"

    # --- heartbeat (healthchecks.io) and daily counters ------------------------------

    def _problems(self) -> list[str]:
        """Problems found by the pipeline's health check (read-only, never creates the DB)."""
        db_path = self._config.paths.db_path
        if not db_path.is_file():
            return []
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
            try:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key = 'health_problems'"
                ).fetchone()
            finally:
                conn.close()
            data = json.loads(row[0]) if row else {}
        except (sqlite3.Error, ValueError):
            return []
        return [str(v.get("text", k)) for k, v in data.items() if isinstance(v, dict)]

    def _heartbeat(self, state: WatchdogState, now: datetime, problems: Sequence[str]) -> None:
        """Ping every 5 minutes; the /fail address (with the reason) while something is
        wrong. When pings stop altogether, healthchecks.io alerts by itself."""
        url = os.environ.get(self._config.health.heartbeat_url_env, "").strip()
        if not url:
            return
        if state.last_ping and now - from_iso(state.last_ping) < HEARTBEAT_EVERY:
            return
        state.last_ping = to_iso(now)  # also on failure: retry in 5 minutes, not every 15 s
        target = url.rstrip("/") + ("/fail" if problems else "")
        body = ("\n".join([*problems, pi_line()]) if problems else f"OK · {pi_line()}").encode()
        try:
            request = urllib.request.Request(target, data=body, method="POST")
            with urllib.request.urlopen(request, timeout=10) as response:
                response.read()
        except OSError as exc:
            logger.warning("heartbeat failed: %s", exc)

    def _count_outage(self, now: datetime) -> None:
        """Count today's outages for the evening digest."""
        key = f"outages:{now.astimezone(self._config.tz).date().isoformat()}"
        try:
            conn = sqlite3.connect(self._config.paths.db_path, timeout=10)
            try:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, '1') ON CONFLICT (key)"
                    " DO UPDATE SET value = CAST(value AS INTEGER) + 1",
                    (key,),
                )
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("could not count the outage: %s", exc)

    def _start_and_wait(self) -> list[UnitStatus]:
        """Start the units and poll for up to ``settle_s``; returns those still down."""
        self._systemd.start(self._units)
        waited = 0.0
        while True:
            down = [s for s in map(self._systemd.status, self._units) if s.down]
            if not down or waited >= self._settle_s:
                return down
            self._sleep(2.0)
            waited += 2.0

    # --- messages ------------------------------------------------------------------

    def _local(self, iso: str) -> str:
        return from_iso(iso).astimezone(self._config.tz).strftime("%H:%M")

    def _cause(self, state: WatchdogState) -> str:
        return " (disco SSD scollegato)" if state.mount_lost else ""

    def _restored_message(self, state: WatchdogState) -> Notification:
        assert state.outage_start is not None and state.recovered_at is not None
        minutes = (from_iso(state.recovered_at) - from_iso(state.outage_start)).total_seconds()
        minutes = max(1, round(minutes / 60))
        return Notification(
            title="Sistema ripristinato",
            message=(
                f"Era fermo dalle {self._local(state.outage_start)} per circa {minutes} min"
                f"{self._cause(state)}. Le clip registrate in quel periodo mancano."
            ),
            priority=4,
            tags=("wrench",),
            click_url=self._link,
        )

    def _down_message(self, state: WatchdogState) -> Notification:
        assert state.outage_start is not None
        if state.mount_lost:
            steps = (
                "1) Ricollega il disco Samsung alla porta USB blu del Pi. "
                '2) Se dopo 1 minuto non arriva "Sistema ripristinato", stacca e '
                "riattacca l'alimentazione del Pi."
            )
        else:
            steps = (
                "1) Stacca e riattacca l'alimentazione del Pi (o da terminale: sudo reboot). "
                "2) Se non basta: journalctl -u blink-describer -n 50"
            )
        return Notification(
            title="Sistema fermo: serve un intervento",
            message=(
                f"Fermo dalle {self._local(state.outage_start)}{self._cause(state)}, le "
                f"clip non vengono registrate. {steps} Intanto riprovo da solo."
            ),
            priority=5,
            tags=("rotating_light",),
            # The app is down too: no link, the instructions are in the text.
            click_url=None,
        )

    def _send(self, state: WatchdogState, notification: Notification) -> bool:
        """True when at least one channel delivered it; otherwise the next run retries."""
        delivered = False
        for notifier in self._notifiers(state.push_subscriptions()):
            try:
                notifier.send(notification)
                delivered = True
            except NotifyError as exc:
                logger.warning("%s via %s failed: %s", notification.title, notifier.channel, exc)
        if delivered:
            logger.info("sent: %s: %s", notification.title, notification.message)
        return delivered


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.watchdog")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    from dotenv import load_dotenv

    if args.env_file.is_file() and os.access(args.env_file, os.R_OK):
        load_dotenv(args.env_file)
    systemd = Systemctl()
    if nothing_to_do(systemd, args.state, datetime.now(UTC)):
        return 0

    from blink_describer.config import ConfigError, load_config

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        logger.error("%s", exc)
        report_broken_config(args.state, datetime.now(UTC), str(exc))
        return 2
    result = Watchdog(config, systemd, args.state, build_notifiers(config)).run_once()
    return 1 if result == "down" else 0


def pi_line() -> str:
    """Temperature, power and memory of the Pi for the ping body (healthchecks.io shows
    it in its event log): an empty reading never blocks the heartbeat."""
    try:
        from blink_describer.pihealth import quick_status, summary_line

        return summary_line(quick_status())
    except Exception:
        logger.exception("reading the Pi status failed")
        return "Pi n/d"


def report_broken_config(state_path: Path, now: datetime, error: str) -> None:
    """config.yaml cannot be read: nothing can be restarted (the services need it too),
    so at least tell healthchecks.io at once, with the error, at most every 5 minutes."""
    url = os.environ.get(HEARTBEAT_ENV, "").strip()
    if not url:
        return
    state = WatchdogState.load(state_path)
    if state.last_ping and now - from_iso(state.last_ping) < HEARTBEAT_EVERY:
        return
    state.last_ping = to_iso(now)
    body = (
        "config.yaml non valido: servizi fermi, watchdog senza effetto. "
        "Correggi il file e verifica con: sudo blinkctl check\n" + error[:800]
    ).encode()
    try:
        request = urllib.request.Request(url.rstrip("/") + "/fail", data=body, method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
    except OSError as exc:
        logger.warning("heartbeat failed: %s", exc)
    try:
        state.save(state_path)
    except OSError as exc:
        logger.warning("could not save the watchdog state: %s", exc)


def nothing_to_do(systemd: Systemd, state_path: Path, now: datetime) -> bool:
    """Cheap check: all units up, no outage to report, subscription copy fresh."""
    state = WatchdogState.load(state_path)
    if state.outage_start is not None or state.refreshed_at is None:
        return False
    if now - from_iso(state.refreshed_at) > REFRESH_EVERY:
        return False
    if os.environ.get(HEARTBEAT_ENV) and (
        state.last_ping is None or now - from_iso(state.last_ping) >= HEARTBEAT_EVERY
    ):
        return False  # heartbeat due
    return not any(systemd.status(unit).down for unit in UNITS)


if __name__ == "__main__":
    sys.exit(main())
