"""Read-only access to the gadget backing image while the SM2 may be writing to it.

Each scan drops the page cache, attaches the image read-only with partition scan,
mounts the (first) partition read-only, lists clips and unmounts. Nothing is ever
written to the image while the gadget is bound: two filesystem drivers writing the
same exFAT volume would corrupt it.
"""

from __future__ import annotations

import logging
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
        partition = Path(f"{loop}p1")
        # Give udev a moment to create the partition node after the partition scan.
        for _ in range(20):
            if partition.exists():
                break
            time.sleep(0.05)
        device = partition if partition.exists() else Path(loop)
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
