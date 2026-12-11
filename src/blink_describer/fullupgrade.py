"""Monthly full upgrade of the Pi (run by blink-full-upgrade.timer, as root).

The daily automatic updates (``deploy/auto-updates.sh``) only install Debian security
fixes. Everything else, kernel and firmware from the Raspberry Pi repository,
cloudflared, NordVPN and TeamViewer included, comes from the equivalent of
``sudo apt update && sudo apt full-upgrade``, done here once a month, on the first
Sunday at 04:30:

1. ``apt-get update``, then a simulation to list what would be installed or removed;
2. nothing to do: record it, no push;
3. ``apt-get full-upgrade`` without questions: changed configuration files keep the
   local version (``--force-confold``), apt waits up to 10 minutes for the lock if
   the daily updates are running;
4. push "Aggiornamento mensile" (system alert) with the packages, or what failed;
   record it in ``full_upgrade_last`` for Diagnostica > Raspberry Pi.

A kernel or firmware update creates ``/run/reboot-required``: blink-reboot.timer
reboots at 05:10 the same night, at a quiet moment, and never while this runs.

    sudo /opt/blink-describer/.venv/bin/python -m blink_describer.fullupgrade --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from blink_describer.config import AppConfig
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import Database, to_iso, utc_now

logger = logging.getLogger("blink_describer.fullupgrade")

SETTING = "full_upgrade_last"
LOCK_WAIT_S = 600
_ENV = {
    "DEBIAN_FRONTEND": "noninteractive",
    "APT_LISTCHANGES_FRONTEND": "none",
    "NEEDRESTART_MODE": "a",  # restart services by itself, never ask
}
_OPTIONS = [
    "-q",
    "-o", f"DPkg::Lock::Timeout={LOCK_WAIT_S}",
    "-o", "Dpkg::Options::=--force-confdef",
    "-o", "Dpkg::Options::=--force-confold",
]  # fmt: skip
_INST = re.compile(r"^Inst (\S+)")
_REMV = re.compile(r"^Remv (\S+)")


@dataclass
class Plan:
    install: list[str] = field(default_factory=list)  # upgraded or new packages
    remove: list[str] = field(default_factory=list)


def parse_simulation(text: str) -> Plan:
    """``apt-get -s full-upgrade`` -> packages it would install and remove."""
    plan = Plan()
    for line in text.splitlines():
        if m := _INST.match(line):
            plan.install.append(m[1])
        elif m := _REMV.match(line):
            plan.remove.append(m[1])
    return plan


@dataclass
class Result:
    ok: bool
    output: str


Runner = Callable[[list[str]], Result]


def run_apt(args: list[str]) -> Result:
    try:
        done = subprocess.run(
            ["apt-get", *_OPTIONS, *args],
            capture_output=True,
            text=True,
            timeout=2 * 3600,
            check=False,
            env={**os.environ, **_ENV},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Result(False, str(exc))
    return Result(done.returncode == 0, done.stdout + done.stderr)


def _shown(names: Sequence[str], limit: int = 5) -> str:
    text = ", ".join(names[:limit])
    return text + (f" e altri {len(names) - limit}" if len(names) > limit else "")


def _last_lines(text: str, n: int = 3) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " ".join(lines[-n:])[:300]


class FullUpgrade:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        notifiers: Sequence[Notifier],
        apt: Runner = run_apt,
        now: Callable[[], datetime] = utc_now,
        reboot_required: Path = Path("/run/reboot-required"),
    ) -> None:
        self._config = config
        self._db = db
        self._notifiers = list(notifiers)
        self._apt = apt
        self._now = now
        self._reboot_required = reboot_required

    def run(self, dry_run: bool = False) -> str:
        """nothing | dry-run | upgraded | failed"""
        update = self._apt(["update"])
        if not update.ok:
            return self._failed("aggiornamento dell'elenco dei pacchetti", update.output)
        simulation = self._apt(["-s", "full-upgrade"])
        if not simulation.ok:
            return self._failed("simulazione", simulation.output)
        plan = parse_simulation(simulation.output)
        if dry_run:
            print("would install:", ", ".join(plan.install) or "nothing")
            print("would remove:", ", ".join(plan.remove) or "nothing")
            return "dry-run"
        if not plan.install and not plan.remove:
            self._record(True, plan)
            logger.info("full upgrade: nothing to do")
            return "nothing"
        upgrade = self._apt(["-y", "full-upgrade"])
        if not upgrade.ok:
            return self._failed("installazione", upgrade.output, plan)
        self._record(True, plan)
        reboot = self._reboot_required.exists()
        message = f"{len(plan.install)} pacchetti aggiornati: {_shown(plan.install)}."
        if plan.remove:
            message += f" Rimossi: {_shown(plan.remove)}."
        message += (
            " Serve un riavvio: alle 05:10, in un momento tranquillo."
            if reboot
            else " Nessun riavvio necessario."
        )
        self._send(Notification("Aggiornamento mensile", message, priority=2, category="system"))
        logger.info("full upgrade done: %s", message)
        return "upgraded"

    def _failed(self, step: str, output: str, plan: Plan | None = None) -> str:
        error = _last_lines(output)
        self._record(False, plan or Plan(), error)
        self._send(
            Notification(
                "Aggiornamento mensile non riuscito",
                f"Errore durante {step}: {error} Controlla con: journalctl -u blink-full-upgrade",
                priority=4,
                tags=("warning",),
                category="system",
            )
        )
        logger.error("full upgrade failed (%s): %s", step, error)
        return "failed"

    def _record(self, ok: bool, plan: Plan, error: str | None = None) -> None:
        data = {
            "at": to_iso(self._now()),
            "ok": ok,
            "installed": plan.install if ok else [],
            "removed": plan.remove if ok else [],
            "error": error,
        }
        self._db.set_setting(SETTING, json.dumps(data))

    def _send(self, notification: Notification) -> None:
        for notifier in self._notifiers:
            try:
                notifier.send(notification)
            except NotifyError as exc:
                logger.warning("upgrade notice via %s failed: %s", notifier.channel, exc)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.fullupgrade")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--dry-run", action="store_true", help="only list what would change")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if os.geteuid() != 0:
        print("Run it with sudo (it installs packages).", file=sys.stderr)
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
        result = FullUpgrade(config, db, notifiers).run(dry_run=args.dry_run)
    finally:
        db.close()
    print(result)
    return 0 if result != "failed" else 1


if __name__ == "__main__":
    sys.exit(main())
