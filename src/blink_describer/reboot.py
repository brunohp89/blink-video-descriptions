"""Reboot only when an update needs it, at a quiet moment (run by blink-reboot.timer).

Debian (and unattended-upgrades) create ``/run/reboot-required`` when an installed
update, typically the kernel or the firmware, only takes effect after a reboot. Every
night at 05:10, after the backup and the Sunday cleanup:

1. no file: nothing to do (most nights);
2. backup, cleanup or an update still running: try again the next night;
3. wait for a quiet moment (no new clip for ``storage.quiet_min``, at most
   ``storage.max_wait_min``), as the cleanup does: the Sync Module has no drive while
   the Pi restarts, and the clips of those 1-2 minutes are lost;
4. push "Riavvio per aggiornamenti" with the packages, record it, reboot.

The hardware watchdog (systemd ``RuntimeWatchdogSec``, on by default in Raspberry Pi
OS) separately reboots a frozen Pi; this module only handles planned reboots.

    sudo /opt/blink-describer/.venv/bin/python -m blink_describer.reboot --dry-run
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
from datetime import datetime, timedelta
from pathlib import Path

from blink_describer.config import AppConfig
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import Database, to_iso, utc_now

logger = logging.getLogger("blink_describer.reboot")

REQUIRED = Path("/run/reboot-required")
PACKAGES = Path("/run/reboot-required.pkgs")
# Never reboot while these run: an update cut halfway can leave the system broken.
BUSY_UNITS = (
    "blink-backup.service",
    "blink-cleanup.service",
    "blink-full-upgrade.service",
    "apt-daily-upgrade.service",
)
SETTING = "reboot_last"


def unit_active(unit: str) -> bool:
    result = subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=15, check=False)
    return result.returncode == 0


def system_reboot() -> None:
    subprocess.run(["systemctl", "reboot"], timeout=60, check=True)


class Rebooter:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        notifiers: Sequence[Notifier],
        is_active: Callable[[str], bool] = unit_active,
        reboot: Callable[[], None] = system_reboot,
        now: Callable[[], datetime] = utc_now,
        sleep: Callable[[float], None] = time.sleep,
        required: Path = REQUIRED,
        packages: Path = PACKAGES,
    ) -> None:
        self._config = config
        self._db = db
        self._notifiers = list(notifiers)
        self._is_active = is_active
        self._reboot = reboot
        self._now = now
        self._sleep = sleep
        self._required = required
        self._packages = packages

    def pending_packages(self) -> list[str]:
        try:
            names = self._packages.read_text().split()
        except OSError:
            return []
        return sorted(set(names))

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

    def run(self, dry_run: bool = False) -> str:
        """not-needed | busy | skipped (no quiet moment) | dry-run | rebooting"""
        if not self._required.exists():
            return "not-needed"
        busy = [unit for unit in BUSY_UNITS if self._is_active(unit)]
        if busy:
            logger.info("reboot required, but %s still running: next night", ", ".join(busy))
            return "busy"
        packages = self.pending_packages()
        if dry_run:
            print("reboot required by:", ", ".join(packages) or "(unknown packages)")
            return "dry-run"
        if not self.wait_quiet():
            logger.info("reboot required, no quiet moment: next night")
            return "skipped"
        shown = ", ".join(packages[:4]) + (
            f" e altri {len(packages) - 4}" if len(packages) > 4 else ""
        )
        message = (
            "Riavvio per completare gli aggiornamenti"
            + (f" ({shown})" if shown else "")
            + ". Torna operativo in 1-2 minuti; le clip di quel momento mancano."
        )
        self._send(Notification("Riavvio del Raspberry Pi", message, priority=2, category="health"))
        self._db.set_setting(SETTING, json.dumps({"at": to_iso(self._now()), "packages": packages}))
        logger.warning("rebooting for: %s", ", ".join(packages) or "unknown packages")
        self._reboot()
        return "rebooting"

    def _send(self, notification: Notification) -> None:
        for notifier in self._notifiers:
            try:
                notifier.send(notification)
            except NotifyError as exc:
                logger.warning("reboot notice via %s failed: %s", notifier.channel, exc)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.reboot")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--dry-run", action="store_true", help="only say whether it would reboot")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if os.geteuid() != 0:
        print("Run it with sudo (it reboots the Pi).", file=sys.stderr)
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
        result = Rebooter(config, db, notifiers).run(dry_run=args.dry_run)
    finally:
        db.close()
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
