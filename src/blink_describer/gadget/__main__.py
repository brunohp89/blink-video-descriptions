"""Command line for the USB gadget (run as root on the Pi 4).

sudo .venv/bin/python -m blink_describer.gadget status
sudo .venv/bin/python -m blink_describer.gadget create-image
sudo .venv/bin/python -m blink_describer.gadget up
sudo .venv/bin/python -m blink_describer.gadget down
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from blink_describer.gadget.configfs import GadgetError, down, ensure_image, status, up

DEFAULT_IMAGE = Path("/mnt/ssd/blink/usb.img")
DEFAULT_MOUNT = Path("/mnt/ssd")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.gadget")
    parser.add_argument("command", choices=["status", "create-image", "up", "down"])
    parser.add_argument("--image", type=Path, default=DEFAULT_IMAGE)
    parser.add_argument("--size-gb", type=int, default=16)
    parser.add_argument(
        "--ssd-mount",
        type=Path,
        default=DEFAULT_MOUNT,
        help="mount point that must exist before creating the image",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.command != "status" and os.geteuid() != 0:
        print("This command needs root: run it with sudo.", file=sys.stderr)
        return 2
    try:
        if args.command == "create-image":
            created = ensure_image(args.image, args.size_gb, require_mount=args.ssd_mount)
            print("created" if created else "already exists", args.image)
        elif args.command == "up":
            up(args.image)
        elif args.command == "down":
            down()
    except GadgetError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    current = status()
    print(f"configured:     {current.configured}")
    print(f"bound to UDC:   {current.bound_udc or '-'}")
    print(f"image:          {current.image or '-'}")
    print(f"available UDCs: {', '.join(current.available_udcs) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
