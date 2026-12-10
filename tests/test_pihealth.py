from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.config import HealthConfig, load_config
from blink_describer.health import HealthMonitor, current_problems
from blink_describer.notifiers.base import Notification
from blink_describer.pihealth import (
    PiStatus,
    count_kernel_events,
    parse_meminfo,
    pi_problems,
    read_only_mounts,
    throttled_labels,
    usb_storage_speeds,
)
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
CFG = HealthConfig()


def test_parsers() -> None:
    mem, swap = parse_meminfo(
        "MemTotal:  4000000 kB\nMemFree: 100 kB\nMemAvailable: 1000000 kB\n"
        "SwapTotal: 204800 kB\nSwapFree: 102400 kB\n"
    )
    assert mem == 25.0 and swap == 100.0
    mounts = (
        "/dev/mmcblk0p2 / ext4 rw,noatime 0 0\n"
        "/dev/sda1 /mnt/ssd ext4 ro,relatime 0 0\n"
        "/dev/loop0 /run/mount/blink vfat ro 0 0\n"
    )
    assert read_only_mounts(mounts, ["/", "/mnt/ssd"]) == ["/mnt/ssd"]
    log = "\n".join([
        "hwmon hwmon1: Undervoltage detected!",
        "hwmon hwmon1: Voltage normalised",
        "usb 2-2: reset SuperSpeed USB device number 2 using xhci_hcd",
        "blk_update_request: I/O error, dev sda, sector 1234 op 0x1:(WRITE)",
        "exFAT-fs (loop0): error, invalid access to FAT",  # the SM2 drive image: ignored
        "I/O error, dev loop0, sector 8",
        "EXT4-fs error (device mmcblk0p2): ext4_find_entry: reading directory",
    ])  # fmt: skip
    under, errors, resets, last = count_kernel_events(log)
    assert (under, errors, resets) == (1, 2, 1) and "mmcblk0p2" in last
    assert throttled_labels(0x50005) == [
        "sottotensione ora", "rallentato ora", "sottotensione dal riavvio",
        "rallentato dal riavvio",
    ]  # fmt: skip
    assert throttled_labels(0) == [] and throttled_labels(None) == []


def test_usb_storage_speeds(tmp_path: Path) -> None:
    ssd = tmp_path / "2-2"
    (ssd / "2-2:1.0").mkdir(parents=True)
    (ssd / "speed").write_text("480\n")
    (ssd / "product").write_text("Portable SSD T7\n")
    (ssd / "2-2:1.0" / "bInterfaceClass").write_text("08\n")
    hub = tmp_path / "usb1"
    (hub / "usb1:1.0").mkdir(parents=True)
    (hub / "speed").write_text("480\n")
    (hub / "usb1:1.0" / "bInterfaceClass").write_text("09\n")
    assert usb_storage_speeds(tmp_path) == ["Portable SSD T7: 480M"]
    assert usb_storage_speeds(tmp_path / "missing") == []


def test_problems_from_status() -> None:
    healthy = PiStatus(temp_c=52.0, throttled=0, mem_available_percent=60.0,
                       root_used_percent=40.0, root_free_gb=18.0)  # fmt: skip
    assert pi_problems(healthy, CFG) == {}

    bad = PiStatus(temp_c=78.0, throttled=0x50000, mem_available_percent=6.0,
                   root_used_percent=93.0, root_free_gb=2.0, read_only=["/mnt/ssd"],
                   under_voltage_24h=2, storage_errors_24h=3,
                   last_storage_error="I/O error, dev sda")  # fmt: skip
    found = pi_problems(bad, CFG)
    assert set(found) == {"pi_power", "pi_heat", "pi_memory", "pi_readonly", "pi_storage",
                          "pi_root_full"}  # fmt: skip
    assert "2 volte in 24 h" in found["pi_power"][0]
    assert found["pi_heat"][1] == timedelta(minutes=10)  # brief peaks do not alert
    assert found["pi_memory"][1] == timedelta(minutes=15)
    assert "dev sda" in found["pi_storage"][0]

    resets = PiStatus(usb_resets_24h=3)
    assert "ricollegato 3 volte" in pi_problems(resets, CFG)["pi_storage"][0]
    assert pi_problems(PiStatus(usb_resets_24h=2), CFG) == {}
    assert "adesso" in pi_problems(PiStatus(throttled=0x1), CFG)["pi_power"][0]


@dataclass
class FakeNotifier:
    sent: list[Notification] = field(default_factory=list)
    channel: str = "webpush"

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


def test_monitor_alerts_stores_snapshot_and_clears(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    notifier = FakeNotifier()
    clock = [T0]
    status = [PiStatus(temp_c=50.0, throttled=0)]
    monitor = HealthMonitor(
        load_config(ROOT / "config.example.yaml"), db, [notifier], now=lambda: clock[0],
        is_active=lambda unit: True, started_at=T0, pi_status=lambda: status[0],
    )  # fmt: skip

    def tick(minutes: int) -> list[str]:
        clock[0] += timedelta(minutes=minutes)
        db.set_setting("ingest_ok_at", clock[0].isoformat())
        db.set_setting("backup_ok_at", clock[0].isoformat())
        monitor.check()
        return [n.title for n in notifier.sent]

    assert tick(5) == []
    snapshot = json.loads(db.get_setting("pi_status") or "{}")
    assert snapshot["temp_c"] == 50.0 and "at" in snapshot

    status[0] = PiStatus(temp_c=79.0, throttled=0x1)
    assert tick(5) == ["Problema: alimentazione del Pi"]  # at once
    assert tick(5) == ["Problema: alimentazione del Pi"]  # heat: not yet 10 minutes
    assert tick(6)[-1] == "Problema: Pi troppo caldo"
    assert {"pi_power", "pi_heat"} <= set(current_problems(db))

    status[0] = PiStatus(temp_c=55.0, throttled=0)
    titles = tick(5)
    assert "Risolto: alimentazione del Pi" in titles and "Risolto: Pi troppo caldo" in titles

    def broken() -> PiStatus:
        raise OSError("sysfs gone")

    monitor = HealthMonitor(
        load_config(ROOT / "config.example.yaml"), db, [notifier], now=lambda: clock[0],
        is_active=lambda unit: True, started_at=T0, pi_status=broken,
    )  # fmt: skip
    clock[0] += timedelta(minutes=5)
    monitor.check()  # a broken reading does not stop the other checks
