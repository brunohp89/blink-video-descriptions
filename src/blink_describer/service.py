"""The pipeline service on the Pi: ingest thread + worker thread.

    sudo /opt/blink-describer/.venv/bin/python -m blink_describer --config config.yaml

Runs as root because ingest mounts the gadget image (loop device). Stops cleanly on
SIGTERM (systemd) or Ctrl+C; a job interrupted mid-way is requeued at the next start.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from types import FrameType

from dotenv import load_dotenv

from blink_describer.access import read_system as read_access
from blink_describer.config import AppConfig, ConfigError, load_config
from blink_describer.describers.base import DescriberError
from blink_describer.describers.factory import build_chain
from blink_describer.ingest.service import IngestService
from blink_describer.notifiers.base import Notifier, NotifyError
from blink_describer.notifiers.webpush import WebPushNotifier
from blink_describer.pihealth import system_reader
from blink_describer.processor.worker import Worker
from blink_describer.storage import Database

logger = logging.getLogger("blink_describer")


def build_notifiers(config: AppConfig) -> list[Notifier]:
    notifiers: list[Notifier] = []
    if config.web is not None:
        try:
            notifiers.append(WebPushNotifier(config.web, config.paths.db_path))
        except NotifyError as exc:
            logger.error("web push disabled: %s", exc)
    return notifiers


def _thread(name: str, target: Callable[[], None]) -> threading.Thread:
    def runner() -> None:
        try:
            target()
        except Exception:
            logger.exception("%s thread crashed", name)
            raise

    thread = threading.Thread(target=runner, name=name, daemon=True)
    thread.start()
    return thread


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--no-ingest", action="store_true", help="run only the worker")
    parser.add_argument("--no-worker", action="store_true", help="run only the ingest")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(threadName)s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpx2", "openai", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # Under systemd the secrets come from EnvironmentFile and .env may be unreadable.
    if args.env_file.is_file() and os.access(args.env_file, os.R_OK):
        load_dotenv(args.env_file)
    try:
        config = load_config(args.config)
        chain = build_chain(config) if not args.no_worker else None
    except (ConfigError, DescriberError) as exc:
        logger.error("%s", exc)
        return 2

    stop_event = threading.Event()

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        logger.info("signal %d received, stopping", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    stop = stop_event.is_set
    db_path = config.paths.db_path

    threads: list[threading.Thread] = []
    if not args.no_ingest:
        threads.append(
            _thread("ingest", lambda: IngestService(config, Database(db_path)).run(stop))
        )
    if chain is not None:
        notifiers = build_notifiers(config)
        if not notifiers:
            logger.warning("no notifier configured: descriptions only, no push")
        threads.append(
            _thread(
                "worker",
                lambda: Worker(
                    config,
                    Database(db_path),
                    chain,
                    notifiers,
                    pi_status=system_reader(config.paths.data_dir),
                    access_reader=read_access,
                ).run(stop),
            )
        )
    presence = config.presence
    if presence is not None and presence.mode != "off":
        from blink_describer.presence import PresenceMonitor

        threads.append(
            _thread("presence", lambda: PresenceMonitor(presence, Database(db_path)).run(stop))
        )
    if not threads:
        logger.error("nothing to run")
        return 2

    while not stop_event.is_set():
        if not all(t.is_alive() for t in threads):
            logger.error("a service thread stopped unexpectedly, exiting")
            stop_event.set()
            return 1
        stop_event.wait(1.0)
    for thread in threads:
        thread.join(timeout=30)
    logger.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
