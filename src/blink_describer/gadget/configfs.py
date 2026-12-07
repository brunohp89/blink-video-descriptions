"""USB mass-storage gadget on the Raspberry Pi 4, via configfs/libcomposite.

The Pi presents a backing image file on the SSD to the Sync Module 2 as a USB flash
drive. The SM2 formats it (exFAT, from the Blink app) and writes clips into it. This
module never formats or writes the image contents: it only creates an empty sparse
file if missing and binds or unbinds the gadget.

All operations are idempotent. Paths are injectable so the logic can be tested on a
plain directory instead of the real ``/sys/kernel/config``.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

GADGET_NAME = "blink"
FUNCTION = "mass_storage.usb0"
CONFIG = "c.1"

# Linux Foundation "Multifunction Composite Gadget" IDs, as used by most Pi gadget
# projects. The SM2 only needs a USB mass-storage device.
_ID_VENDOR = "0x1d6b"
_ID_PRODUCT = "0x0104"
_BCD_DEVICE = "0x0100"
_BCD_USB = "0x0200"


class GadgetError(RuntimeError):
    """The gadget cannot be configured (missing UDC, image, mount, permissions)."""


@dataclass(frozen=True)
class GadgetPaths:
    configfs: Path = Path("/sys/kernel/config/usb_gadget")
    udc_class: Path = Path("/sys/class/udc")

    @property
    def gadget(self) -> Path:
        return self.configfs / GADGET_NAME


@dataclass(frozen=True)
class GadgetStatus:
    configured: bool
    bound_udc: str | None
    image: str | None
    available_udcs: tuple[str, ...]

    @property
    def bound(self) -> bool:
        return self.bound_udc is not None


def _write(path: Path, value: str) -> None:
    path.write_text(value + "\n" if value else "\n", encoding="ascii")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""


def available_udcs(paths: GadgetPaths) -> tuple[str, ...]:
    if not paths.udc_class.is_dir():
        return ()
    return tuple(sorted(p.name for p in paths.udc_class.iterdir()))


def ensure_image(image: Path, size_gb: int, require_mount: Path | None = None) -> bool:
    """Create an empty sparse backing image if missing. Returns True if created.

    ``require_mount``: refuse to create the image unless this path is a mount point,
    so a missing SSD never results in a 16 GB file on the SD card.
    """
    if require_mount is not None and not os.path.ismount(require_mount):
        raise GadgetError(f"{require_mount} is not mounted: is the SSD connected?")
    if image.exists():
        return False
    image.parent.mkdir(parents=True, exist_ok=True)
    with image.open("xb") as handle:
        handle.truncate(size_gb * 1024**3)
    logger.info("created sparse image %s (%d GB), not formatted", image, size_gb)
    return True


def status(paths: GadgetPaths = GadgetPaths()) -> GadgetStatus:
    gadget = paths.gadget
    lun = gadget / "functions" / FUNCTION / "lun.0" / "file"
    udc = _read(gadget / "UDC")
    return GadgetStatus(
        configured=gadget.is_dir(),
        bound_udc=udc or None,
        image=_read(lun) or None,
        available_udcs=available_udcs(paths),
    )


def _load_libcomposite() -> None:
    result = subprocess.run(
        ["modprobe", "libcomposite"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise GadgetError(f"modprobe libcomposite failed: {result.stderr.strip()}")


def up(
    image: Path,
    paths: GadgetPaths = GadgetPaths(),
    serial: str = "blinkdescriber0001",
    load_module: bool = True,
) -> GadgetStatus:
    """Configure the mass-storage gadget for ``image`` and bind it to the UDC."""
    current = status(paths)
    if current.bound and current.image == str(image):
        logger.info("gadget already bound to %s with %s", current.bound_udc, image)
        return current
    if not image.is_file():
        raise GadgetError(f"backing image not found: {image}")
    if load_module:
        _load_libcomposite()
    udcs = available_udcs(paths)
    if not udcs:
        raise GadgetError(
            "no USB device controller: check dtoverlay=dwc2,dr_mode=peripheral and reboot"
        )
    if current.bound:
        down(paths)

    g = paths.gadget
    g.mkdir(parents=True, exist_ok=True)
    _write(g / "idVendor", _ID_VENDOR)
    _write(g / "idProduct", _ID_PRODUCT)
    _write(g / "bcdDevice", _BCD_DEVICE)
    _write(g / "bcdUSB", _BCD_USB)
    strings = g / "strings" / "0x409"
    strings.mkdir(parents=True, exist_ok=True)
    _write(strings / "serialnumber", serial)
    _write(strings / "manufacturer", "blink-describer")
    _write(strings / "product", "Blink storage")

    config = g / "configs" / CONFIG
    (config / "strings" / "0x409").mkdir(parents=True, exist_ok=True)
    _write(config / "strings" / "0x409" / "configuration", "Mass Storage")
    _write(config / "MaxPower", "100")  # mA requested from the host: the Pi has its own PSU

    function = g / "functions" / FUNCTION
    (function / "lun.0").mkdir(parents=True, exist_ok=True)
    _write(function / "stall", "0")
    lun = function / "lun.0"
    _write(lun / "cdrom", "0")
    _write(lun / "ro", "0")
    _write(lun / "removable", "1")
    _write(lun / "nofua", "0")
    _write(lun / "file", str(image))

    link = config / FUNCTION
    if not link.exists():
        link.symlink_to(function)

    _write(g / "UDC", udcs[0])
    logger.info("gadget bound to %s with %s", udcs[0], image)
    return status(paths)


def down(paths: GadgetPaths = GadgetPaths()) -> GadgetStatus:
    """Unbind and remove the gadget. The SM2 sees the drive as removed."""
    g = paths.gadget
    if not g.is_dir():
        return status(paths)
    if _read(g / "UDC"):
        _write(g / "UDC", "")
    link = g / "configs" / CONFIG / FUNCTION
    if link.is_symlink():
        link.unlink()
    # Standard configfs teardown, children first. lun.0 is a default group that the
    # kernel removes together with the function directory.
    real = paths.configfs.is_relative_to("/sys")
    for directory in (
        g / "configs" / CONFIG / "strings" / "0x409",
        g / "configs" / CONFIG,
        g / "functions" / FUNCTION,
        g / "strings" / "0x409",
        g,
    ):
        _remove_dir(directory, real)
    logger.info("gadget removed")
    return status(paths)


def _remove_dir(directory: Path, real_configfs: bool) -> None:
    if not directory.is_dir():
        return
    if not real_configfs:
        # Plain directory used in tests: attribute files are ordinary files.
        shutil.rmtree(directory)
        return
    try:
        directory.rmdir()
    except OSError as exc:
        raise GadgetError(f"cannot remove {directory}: {exc}") from exc
