"""Access to the gadget backing image.

Each ingest scan drops the page cache, attaches the image read-only with partition
scan, mounts the (first) partition read-only, lists clips and unmounts. Nothing is
ever written to the image while the gadget is bound: two filesystem drivers writing
the same exFAT volume would corrupt it. The weekly cleanup is the only writer: it
takes ``image_lock`` (so no ingest scan runs), unbinds the gadget, and only then uses
``mounted_read_write``.
"""

from __future__ import annotations

import fcntl
import logging
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)


class ImageError(RuntimeError):
    """The image cannot be attached or mounted."""


@dataclass(frozen=True)
class ImageClip:
    rel_path: PurePosixPath  # relative to the volume root, e.g. blink/26-12/26-12-07/...
    size_bytes: int
    mtime: float


def _run(args: list[str]) -> str:
    result = subprocess.run(args, capture_output=True, text=True, check=False, timeout=60)
    if result.returncode != 0:
        raise ImageError(f"{' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def drop_caches() -> None:
    """Make the next read see what the SM2 wrote, not stale cached blocks."""
    _run(["sync"])
    Path("/proc/sys/vm/drop_caches").write_text("3\n", encoding="ascii")


def lock_path(image: Path) -> Path:
    return image.with_name(image.name + ".lock")


@contextmanager
def image_lock(image: Path, wait_s: float = 0.0) -> Iterator[bool]:
    """Exclusive lock shared by the ingest scans and the cleanup.

    Yields True when held; False when another process holds it and ``wait_s`` ran out.
    """
    fd = os.open(lock_path(image), os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + wait_s
    held = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.5)
        yield held
    finally:
        if held:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _partition(loop: str) -> Path:
    partition = Path(f"{loop}p1")
    # Give udev a moment to create the partition node after the partition scan.
    for _ in range(20):
        if partition.exists():
            break
        time.sleep(0.05)
    return partition if partition.exists() else Path(loop)


@contextmanager
def attached(image: Path, read_only: bool = True) -> Iterator[Path]:
    """Attach ``image`` to a loop device; yields its first partition (or the device)."""
    if not image.is_file():
        raise ImageError(f"image not found: {image}")
    args = ["losetup", "--partscan", "--find", "--show", str(image)]
    if read_only:
        args.insert(1, "--read-only")
    loop = _run(args)
    try:
        yield _partition(loop)
    finally:
        try:
            _run(["losetup", "--detach", loop])
        except ImageError as exc:
            logger.error("%s", exc)


@contextmanager
def mounted_read_write(image: Path) -> Iterator[Path]:
    """Mount ``image`` read-write. Only with the gadget unbound and ``image_lock`` held."""
    drop_caches()
    with attached(image, read_only=False) as device:
        mount_dir = Path(tempfile.mkdtemp(prefix="blink-image-rw-"))
        try:
            _run(["mount", "-o", "rw", str(device), str(mount_dir)])
            try:
                yield mount_dir
            finally:
                _run(["sync"])
                _run(["umount", str(mount_dir)])
        finally:
            mount_dir.rmdir()


@contextmanager
def mounted_read_only(image: Path) -> Iterator[Path]:
    """Attach and mount ``image`` read-only; always detach afterwards."""
    if not image.is_file():
        raise ImageError(f"image not found: {image}")
    drop_caches()
    loop = _run(["losetup", "--read-only", "--partscan", "--find", "--show", str(image)])
    mount_dir = Path(tempfile.mkdtemp(prefix="blink-image-"))
    mounted = False
    try:
        device = _partition(loop)
        _run(["mount", "-o", "ro", str(device), str(mount_dir)])
        mounted = True
        yield mount_dir
    finally:
        if mounted:
            try:
                _run(["umount", str(mount_dir)])
            except ImageError as exc:
                logger.error("%s", exc)
        try:
            _run(["losetup", "--detach", loop])
        except ImageError as exc:
            logger.error("%s", exc)
        mount_dir.rmdir()


def list_clips(root: Path) -> list[ImageClip]:
    """All .mp4 files under the volume root, sorted by path."""
    clips: list[ImageClip] = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() != ".mp4" or not path.is_file():
            continue
        stat = path.stat()
        clips.append(
            ImageClip(
                rel_path=PurePosixPath(path.relative_to(root).as_posix()),
                size_bytes=stat.st_size,
                mtime=stat.st_mtime,
            )
        )
    return clips
