"""Health of the Raspberry Pi itself: power, heat, memory, disks, kernel errors.

Read every 5 minutes by the health monitor (in the describer service, as root) from
files the kernel exposes, plus ``journalctl -k`` for the last 24 hours. Nothing here
writes to the system. ``read_status`` returns a snapshot that is

* stored in the ``pi_status`` setting, for the Raspberry Pi panel of Diagnostica;
* turned into health problems by ``pi_problems`` (pushed once, cleared when fixed,
  listed in the evening digest and sent to healthchecks.io).

Firmware throttling flags (``get_throttled``): bit 0 under-voltage now, 1 frequency
capped, 2 throttled, 3 soft temperature limit; bits 16-19 the same "since boot".
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from pathlib import Path

from blink_describer.config import HealthConfig

THROTTLED_SYSFS = Path("/sys/devices/platform/soc/soc:firmware/get_throttled")
THERMAL = Path("/sys/class/thermal/thermal_zone0/temp")
USB_DEVICES = Path("/sys/bus/usb/devices")
# Automatic updates (deploy/auto-updates.sh): apt touches the stamp after each
# successful daily refresh; Debian creates the flag when an update needs a reboot.
AUTO_UPDATES_CONF = Path("/etc/apt/apt.conf.d/20auto-upgrades")
# Any of these, the newest, says when the automatic updates last ran.
UPDATE_STAMPS = (
    Path("/var/lib/apt/periodic/update-success-stamp"),
    Path("/var/lib/apt/periodic/upgrade-stamp"),
    Path("/var/lib/apt/periodic/unattended-upgrades-stamp"),
    Path("/var/log/unattended-upgrades/unattended-upgrades.log"),
)
# The mounts of the real system: the describer service runs with ProtectSystem=strict,
# so in its own /proc/mounts "/" always looks read-only (a false alarm).
HOST_MOUNTS = Path("/proc/1/mounts")
REBOOT_REQUIRED = Path("/run/reboot-required")

UNDER_VOLTAGE_NOW, CAPPED_NOW, THROTTLED_NOW, SOFT_TEMP_NOW = 0x1, 0x2, 0x4, 0x8
UNDER_VOLTAGE_BOOT, THROTTLED_BOOT = 0x10000, 0x40000

# Kernel messages worth counting (last 24 h).
_UNDER_VOLTAGE = re.compile(r"under-?voltage detected", re.IGNORECASE)
_STORAGE_ERROR = re.compile(
    r"I/O error|EXT4-fs error|exfat.*error|Buffer I/O error|"
    r"mmc\d+: .*(?:error|timed? ?out)|blk_update_request: .*error",
    re.IGNORECASE,
)
_LOOP = re.compile(r"\bloop\d+\b")
_USB_RESET = re.compile(r"usb \S+: reset .*USB device|uas_eh_\w+_handler", re.IGNORECASE)


@dataclass
class PiStatus:
    temp_c: float | None = None
    temp_min_24h: float | None = None  # filled by the health monitor from its samples
    temp_max_24h: float | None = None
    throttled: int | None = None
    mem_available_percent: float | None = None
    swap_used_mb: float | None = None
    load_15m: float | None = None
    cpus: int = 4
    uptime_days: float | None = None
    root_used_percent: float | None = None
    root_free_gb: float | None = None
    read_only: list[str] = field(default_factory=list)
    usb_storage: list[str] = field(default_factory=list)  # "Portable SSD T7: 480M"
    under_voltage_24h: int = 0
    storage_errors_24h: int = 0
    usb_resets_24h: int = 0
    last_storage_error: str = ""
    auto_updates: bool = False
    updates_age_days: float | None = None  # since the last successful daily update run
    reboot_pending_days: float | None = None  # None: no update waiting for a reboot

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def parse_meminfo(text: str) -> tuple[float | None, float | None]:
    """(available memory %, swap used MB) from /proc/meminfo."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[key] = int(parts[0])  # kB
    total, available = values.get("MemTotal"), values.get("MemAvailable")
    mem = 100.0 * available / total if total and available is not None else None
    swap = None
    if "SwapTotal" in values and "SwapFree" in values:
        swap = (values["SwapTotal"] - values["SwapFree"]) / 1024
    return mem, swap


def read_only_mounts(mounts_text: str, watched: list[str]) -> list[str]:
    """The watched mount points that are mounted read-only (e.g. after disk errors)."""
    out: list[str] = []
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[1] in watched and "ro" in parts[3].split(","):
            out.append(parts[1])
    return sorted(set(out))


def count_kernel_events(log: str) -> tuple[int, int, int, str]:
    """(under-voltage events, storage errors, USB resets, last storage error line)."""
    under = errors = resets = 0
    last = ""
    for line in log.splitlines():
        if _LOOP.search(line):
            continue  # the Sync Module's drive image: written by the SM2 while mounted
        if _UNDER_VOLTAGE.search(line):
            under += 1
        elif _STORAGE_ERROR.search(line):
            errors += 1
            last = line.strip()
        elif _USB_RESET.search(line):
            resets += 1
    return under, errors, resets, last[-200:]


def usb_storage_speeds(root: Path = USB_DEVICES) -> list[str]:
    """USB mass storage devices plugged into the Pi with their link speed (Mbit/s)."""
    out: list[str] = []
    if not root.is_dir():
        return out
    for device in sorted(root.iterdir()):
        speed = device / "speed"
        if not speed.is_file():
            continue
        classes = {
            p.read_text().strip()
            for p in device.glob(f"{device.name}:*/bInterfaceClass")
            if p.is_file()
        }
        if "08" not in classes:  # mass storage
            continue
        name_file = device / "product"
        name = name_file.read_text().strip() if name_file.is_file() else device.name
        out.append(f"{name}: {speed.read_text().strip()}M")
    return out


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def _run(cmd: list[str]) -> str | None:
    if shutil.which(cmd[0]) is None:
        return None
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def read_throttled() -> int | None:
    raw = _read(THROTTLED_SYSFS)
    if raw is None:
        out = _run(["vcgencmd", "get_throttled"])  # "throttled=0x50000"
        raw = out.split("=", 1)[1] if out and "=" in out else None
    try:
        return int(raw.strip(), 16) if raw else None
    except ValueError:
        return None


def read_status(watched_mounts: list[str]) -> PiStatus:
    """A snapshot of the Pi's health (each reading is None when not available)."""
    status = PiStatus()
    status.temp_c = read_temp()
    status.throttled = read_throttled()
    if meminfo := _read(Path("/proc/meminfo")):
        mem, swap = parse_meminfo(meminfo)
        status.mem_available_percent = round(mem, 1) if mem is not None else None
        status.swap_used_mb = round(swap) if swap is not None else None
    if load := _read(Path("/proc/loadavg")):
        status.load_15m = float(load.split()[2])
    if uptime := _read(Path("/proc/uptime")):
        status.uptime_days = round(float(uptime.split()[0]) / 86400, 1)
    status.cpus = os.cpu_count() or 4
    try:
        root = shutil.disk_usage("/")
        status.root_used_percent = round(100.0 * root.used / root.total, 1)
        status.root_free_gb = round(root.free / 1e9, 1)
    except OSError:
        pass
    if mounts := _read(HOST_MOUNTS) or _read(Path("/proc/mounts")):
        status.read_only = read_only_mounts(mounts, watched_mounts)
    status.usb_storage = usb_storage_speeds()
    read_updates(status)
    log = _run(["journalctl", "-k", "--since", "24 hours ago", "--no-pager", "-o", "cat"])
    if log:
        under, errors, resets, last = count_kernel_events(log)
        status.under_voltage_24h, status.storage_errors_24h = under, errors
        status.usb_resets_24h, status.last_storage_error = resets, last
    return status


# --- problems --------------------------------------------------------------------------

Problem = tuple[str, timedelta]


def pi_problems(status: PiStatus, cfg: HealthConfig) -> dict[str, Problem]:
    """Health problems from a snapshot: key -> (Italian text, how long before alerting)."""
    found: dict[str, Problem] = {}
    flags = status.throttled or 0
    if flags & UNDER_VOLTAGE_NOW or status.under_voltage_24h:
        when = (
            "adesso" if flags & UNDER_VOLTAGE_NOW else f"{status.under_voltage_24h} volte in 24 h"
        )
        found["pi_power"] = (
            f"Alimentazione insufficiente ({when}): usa l'alimentatore ufficiale 5,1 V 3 A "
            "e un cavo corto; la sottotensione corrompe SD e SSD.",
            timedelta(0),
        )
    if status.temp_c is not None and status.temp_c >= cfg.pi_temp_critical_c:
        found["pi_heat_critical"] = (
            f"Temperatura critica: {status.temp_c:.0f} °C "
            f"(soglia {cfg.pi_temp_critical_c:.0f} °C). "
            "Il Pi rallenta e rischia di bloccarsi: controlla subito ventola, case e che "
            "non sia coperto o vicino a fonti di calore.",
            timedelta(0),
        )
    hot = status.temp_c is not None and status.temp_c >= cfg.pi_temp_c
    if hot or flags & (THROTTLED_NOW | SOFT_TEMP_NOW):
        temp = f"{status.temp_c:.0f} °C" if status.temp_c is not None else "rallentato"
        found["pi_heat"] = (
            f"Il Raspberry Pi scalda troppo ({temp}): controlla ventola, case e posizione.",
            timedelta(minutes=10),
        )
    mem = status.mem_available_percent
    if mem is not None and mem < cfg.pi_mem_free_percent:
        found["pi_memory"] = (
            f"Memoria quasi finita (libera {mem:.0f}%): un riavvio dei servizi aiuta "
            "(sudo blinkctl restart); se si ripete, c'è una perdita di memoria.",
            timedelta(minutes=15),
        )
    if status.read_only:
        found["pi_readonly"] = (
            f"Disco in sola lettura: {', '.join(status.read_only)}. Di solito dopo errori "
            "del disco: guarda Diagnostica e sudo dmesg, poi riavvia.",
            timedelta(0),
        )
    if status.storage_errors_24h:
        found["pi_storage"] = (
            f"{status.storage_errors_24h} errori di lettura/scrittura del disco in 24 h "
            f"(SD o SSD): {status.last_storage_error[:120]}",
            timedelta(0),
        )
    elif status.usb_resets_24h >= cfg.pi_usb_resets_24h:
        found["pi_storage"] = (
            f"L'SSD si è scollegato e ricollegato {status.usb_resets_24h} volte in 24 h: "
            "controlla cavo e alimentazione.",
            timedelta(0),
        )
    if status.auto_updates and (
        status.updates_age_days is None or status.updates_age_days > cfg.pi_updates_max_days
    ):
        since = (
            f"da {status.updates_age_days:.0f} giorni"
            if status.updates_age_days is not None
            else "mai riusciti"
        )
        found["pi_updates"] = (
            f"Aggiornamenti automatici fermi ({since}): controlla con "
            "systemctl status apt-daily.timer e sudo unattended-upgrade --dry-run.",
            timedelta(0),
        )
    pending = status.reboot_pending_days
    if pending is not None and pending > cfg.pi_reboot_pending_days:
        found["pi_reboot_pending"] = (
            f"Un aggiornamento aspetta il riavvio da {pending:.0f} giorni (riavvio notturno "
            "sempre rimandato): riavvia tu con sudo reboot in un momento tranquillo.",
            timedelta(0),
        )
    used = status.root_used_percent
    if used is not None and used >= cfg.pi_root_percent:
        found["pi_root_full"] = (
            f"La scheda SD è piena al {used:.0f}% ({status.root_free_gb} GB liberi): "
            "sudo journalctl --vacuum-size=100M e sudo apt clean liberano spazio.",
            timedelta(0),
        )
    return found


PI_TITLES = {
    "pi_power": "alimentazione del Pi",
    "pi_heat": "Pi troppo caldo",
    "pi_heat_critical": "temperatura critica del Pi",
    "pi_memory": "memoria del Pi",
    "pi_readonly": "disco in sola lettura",
    "pi_storage": "errori del disco",
    "pi_root_full": "scheda SD piena",
    "pi_updates": "aggiornamenti fermi",
    "pi_reboot_pending": "riavvio in attesa",
}

StatusReader = Callable[[], PiStatus]


def read_updates(
    status: PiStatus,
    conf: Path = AUTO_UPDATES_CONF,
    stamp: Path | Sequence[Path] = UPDATE_STAMPS,
    flag: Path = REBOOT_REQUIRED,
    now: float | None = None,
) -> None:
    """Automatic updates on, days since their last run, days a reboot has been waiting."""
    import time

    current = time.time() if now is None else now
    text = _read(conf) or ""
    status.auto_updates = 'Unattended-Upgrade "1"' in text
    times: list[float] = []
    for path in [stamp] if isinstance(stamp, Path) else stamp:
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            continue
    status.updates_age_days = round((current - max(times)) / 86400, 1) if times else None
    try:
        status.reboot_pending_days = round((current - flag.stat().st_mtime) / 86400, 1)
    except OSError:
        status.reboot_pending_days = None


def read_temp() -> float | None:
    temp = _read(THERMAL)
    if temp and temp.strip().lstrip("-").isdigit():
        return round(int(temp) / 1000, 1)
    out = _run(["vcgencmd", "measure_temp"])  # "temp=54.0'C"
    try:
        return float(out.split("=", 1)[1].split("'")[0]) if out and "=" in out else None
    except ValueError:
        return None


def quick_status() -> PiStatus:
    """Temperature, power flags and memory only: cheap enough for the watchdog."""
    status = PiStatus(temp_c=read_temp(), throttled=read_throttled())
    if meminfo := _read(Path("/proc/meminfo")):
        mem, _ = parse_meminfo(meminfo)
        status.mem_available_percent = round(mem, 1) if mem is not None else None
    return status


def summary_line(status: PiStatus) -> str:
    """One line for the healthchecks.io ping, e.g. "Pi 54 °C · alimentazione ok · ..."."""
    parts = [f"Pi {status.temp_c:.0f} °C" if status.temp_c is not None else "Pi temperatura n/d"]
    if status.throttled is not None:
        flags = throttled_labels(status.throttled)
        parts.append("alimentazione ok" if not flags else ", ".join(flags))
    if status.mem_available_percent is not None:
        parts.append(f"memoria libera {status.mem_available_percent:.0f}%")
    return " · ".join(parts)


def mount_point(path: Path) -> str:
    """The mount point holding a path (e.g. /mnt/ssd for the data folder)."""
    current = path.resolve()
    while not current.is_mount() and current != current.parent:
        current = current.parent
    return str(current)


def system_reader(data_dir: Path) -> StatusReader:
    """Reads the real Pi: the root filesystem and the SSD are watched for read-only."""
    watched = sorted({"/", mount_point(data_dir)})
    return lambda: read_status(watched)


def throttled_labels(flags: int | None) -> list[str]:
    """Italian labels for the firmware flags, for Diagnostica."""
    if flags is None:
        return []
    labels = {
        UNDER_VOLTAGE_NOW: "sottotensione ora", CAPPED_NOW: "frequenza limitata ora",
        THROTTLED_NOW: "rallentato ora", SOFT_TEMP_NOW: "limite di temperatura ora",
        UNDER_VOLTAGE_BOOT: "sottotensione dal riavvio", 0x20000: "frequenza limitata dal riavvio",
        THROTTLED_BOOT: "rallentato dal riavvio", 0x80000: "limite di temperatura dal riavvio",
    }  # fmt: skip
    return [label for bit, label in labels.items() if flags & bit]
