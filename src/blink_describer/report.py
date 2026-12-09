"""Health report of the Pi, for the Phase 0b soak and later checks.

    sudo /opt/blink-describer/.venv/bin/python -m blink_describer.report

Prints uptime, power (``vcgencmd get_throttled``), the SSD's USB link, the Phase 0b
monitor CSV summary, disk/USB kernel errors, watchdog interventions and clips per
day. Read-only.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import sqlite3
import statistics
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from blink_describer.config import ConfigError, load_config

KERNEL_PATTERNS = (
    "i/o error",
    "usb disconnect",
    "reset high-speed",
    "reset superspeed",
    "offline",
    "under-voltage",
    "sda",
)
WATCHDOG_PATTERNS = ("stopped:", "sent:", "running again")


def _run(*cmd: str) -> str:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"({cmd[0]} not available: {exc})"
    return (result.stdout or result.stderr).strip()


def _section(title: str) -> None:
    print(f"\n== {title}")


def _grep(text: str, patterns: Sequence[str], last: int) -> list[str]:
    lines = [line for line in text.splitlines() if any(p in line.lower() for p in patterns)]
    return lines[-last:]


def csv_summary(path: Path) -> str:
    if not path.is_file():
        return f"({path} not found)"
    rows = list(csv.DictReader(path.open()))
    if not rows:
        return "(empty)"
    delays = sorted(float(r["stable_delay_s"]) for r in rows if r.get("stable_delay_s"))
    text = (
        f"{len(rows)} clips, recorded {rows[0]['recorded_at_utc'][:16]} -> "
        f"{rows[-1]['recorded_at_utc'][:16]} UTC"
    )
    if delays:
        p95 = delays[int(0.95 * (len(delays) - 1))]
        text += (
            f"\nstable after: median {statistics.median(delays):.0f} s, p95 {p95:.0f} s, "
            f"max {delays[-1]:.0f} s; without delay: {len(rows) - len(delays)}"
        )
    return text


def clips_per_day(db_path: Path, tz_name: str, days: int = 7) -> list[str]:
    from zoneinfo import ZoneInfo

    if not db_path.is_file():
        return [f"({db_path} not found)"]
    tz = ZoneInfo(tz_name)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        stamps = [r[0] for r in conn.execute("SELECT recorded_at_utc FROM clips")]
    finally:
        conn.close()
    by_day: dict[str, list[datetime]] = {}
    for stamp in stamps:
        local = datetime.fromisoformat(stamp).astimezone(tz)
        by_day.setdefault(local.date().isoformat(), []).append(local)
    out = []
    for day in sorted(by_day, reverse=True)[:days]:
        times = sorted(by_day[day])
        gap = max(
            ((b - a).total_seconds() / 3600 for a, b in itertools.pairwise(times)),
            default=0.0,
        )
        out.append(
            f"{day}: {len(times)} clips, {times[0]:%H:%M}-{times[-1]:%H:%M}, "
            f"longest gap {gap:.1f} h"
        )
    return out or ["(no clips)"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.report")
    parser.add_argument("--config", type=Path, default=Path("/opt/blink-describer/config.yaml"))
    parser.add_argument("--csv", type=Path, default=Path("/opt/blink-describer/phase0b_watch.csv"))
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"config: {exc}", file=sys.stderr)
        return 2

    print(f"Report {datetime.now(UTC).astimezone(config.tz):%Y-%m-%d %H:%M %Z}")
    _section("UPTIME")
    print(_run("uptime"))
    _section("POWER (0x0 = never under-voltage since boot)")
    print(_run("vcgencmd", "get_throttled"))
    _section("SSD USB LINK (5000M = USB 3)")
    tree = _run("lsusb", "-t").splitlines()
    print("\n".join(line for line in tree if "Mass Storage" in line or "Bus" in line) or tree[0])
    _section("PHASE 0B MONITOR CSV")
    print(csv_summary(args.csv))
    _section("KERNEL: DISK AND USB (journal, 2 days)")
    # The journal keeps the kernel log for days; dmesg's ring buffer is overwritten by
    # the loop mounts of every ingest scan within hours.
    kernel = _run("journalctl", "-k", "--since", "-2 days", "--no-pager")
    hits = _grep(kernel, KERNEL_PATTERNS, 10_000)
    print(f"{len(hits)} matching lines in 2 days" + (", last 15:" if hits else ""))
    print("\n".join(hits[-15:]))
    _section("WATCHDOG INTERVENTIONS (2 days)")
    journal = _run("journalctl", "-u", "blink-watchdog", "--since", "-2 days", "--no-pager")
    print("\n".join(_grep(journal, WATCHDOG_PATTERNS, 10)) or "(none)")
    _section("CLIPS PER DAY (local time)")
    print("\n".join(clips_per_day(config.paths.db_path, config.timezone)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
