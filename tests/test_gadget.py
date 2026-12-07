from __future__ import annotations

from pathlib import Path

import pytest

from blink_describer.gadget.configfs import (
    GadgetError,
    GadgetPaths,
    down,
    ensure_image,
    status,
    up,
)


@pytest.fixture
def paths(tmp_path: Path) -> GadgetPaths:
    udc = tmp_path / "udc"
    (udc / "fe980000.usb").mkdir(parents=True)
    configfs = tmp_path / "configfs"
    configfs.mkdir()
    return GadgetPaths(configfs=configfs, udc_class=udc)


def test_ensure_image_is_sparse_and_idempotent(tmp_path: Path) -> None:
    image = tmp_path / "blink" / "usb.img"
    assert ensure_image(image, size_gb=16)
    assert image.stat().st_size == 16 * 1024**3
    assert image.stat().st_blocks * 512 < 1024**2  # sparse: almost no disk used
    assert not ensure_image(image, size_gb=16)


def test_ensure_image_requires_ssd_mount(tmp_path: Path) -> None:
    with pytest.raises(GadgetError, match="not mounted"):
        ensure_image(tmp_path / "usb.img", 1, require_mount=tmp_path / "ssd")


def test_up_status_down(paths: GadgetPaths, tmp_path: Path) -> None:
    image = tmp_path / "usb.img"
    ensure_image(image, 1)
    current = up(image, paths, load_module=False)
    assert current.bound_udc == "fe980000.usb"
    assert current.image == str(image)
    lun = paths.gadget / "functions" / "mass_storage.usb0" / "lun.0"
    assert (lun / "removable").read_text().strip() == "1"
    assert (lun / "ro").read_text().strip() == "0"
    assert (paths.gadget / "configs" / "c.1" / "mass_storage.usb0").is_symlink()
    # Idempotent: a second up changes nothing.
    assert up(image, paths, load_module=False) == current
    gone = down(paths)
    assert not gone.configured and not gone.bound
    assert down(paths) == status(paths)


def test_up_without_udc_or_image(paths: GadgetPaths, tmp_path: Path) -> None:
    with pytest.raises(GadgetError, match="image not found"):
        up(tmp_path / "missing.img", paths, load_module=False)
    image = tmp_path / "usb.img"
    ensure_image(image, 1)
    no_udc = GadgetPaths(configfs=paths.configfs, udc_class=tmp_path / "none")
    with pytest.raises(GadgetError, match="dwc2"):
        up(image, no_udc, load_module=False)
