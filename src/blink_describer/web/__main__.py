"""Web app commands.

.venv/bin/python -m blink_describer.web serve          # start the app (127.0.0.1:8080)
.venv/bin/python -m blink_describer.web hash-password  # hash for WEB_PASSWORD_HASH
.venv/bin/python -m blink_describer.web new-secrets    # WEB_SESSION_SECRET + VAPID key
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import secrets
import sys
from collections.abc import Sequence
from pathlib import Path

from dotenv import load_dotenv

from blink_describer.config import ConfigError, load_config
from blink_describer.notifiers.webpush import generate_vapid_keys
from blink_describer.web.auth import hash_password


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blink_describer.web")
    parser.add_argument("command", choices=["serve", "hash-password", "new-secrets"])
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args = parser.parse_args(argv)

    if args.command == "hash-password":
        password = getpass.getpass("New app password: ")
        if len(password) < 12:
            print("Use at least 12 characters.", file=sys.stderr)
            return 2
        if getpass.getpass("Repeat it: ") != password:
            print("The two passwords differ.", file=sys.stderr)
            return 2
        print(f"WEB_PASSWORD_HASH='{hash_password(password)}'")
        return 0

    if args.command == "new-secrets":
        private, public = generate_vapid_keys()
        print(f"WEB_SESSION_SECRET={secrets.token_urlsafe(48)}")
        print(f"WEB_VAPID_PRIVATE_KEY={private}")
        print(f"# VAPID public key (served to the phones by the app): {public}", file=sys.stderr)
        return 0

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # Under systemd the secrets come from EnvironmentFile and .env may be unreadable.
    if args.env_file.is_file() and os.access(args.env_file, os.R_OK):
        load_dotenv(args.env_file)
    try:
        config = load_config(args.config)
        from blink_describer.web.app import create_app

        app = create_app(config)
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    import uvicorn

    assert config.web is not None
    uvicorn.run(
        app,
        host=config.web.host,
        port=config.web.port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
