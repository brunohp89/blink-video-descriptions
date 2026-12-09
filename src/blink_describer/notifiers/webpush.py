"""Web Push notifications to the phones subscribed in the web app.

Each phone that enables notifications in the app stores a push subscription in the
database. A notification is encrypted for each subscription (RFC 8291) and handed to
the browser's push service (Google's for Chrome on Android), which cannot read it.
Subscriptions the push service reports as gone (404/410) are removed.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from blink_describer.config import WebConfig
from blink_describer.notifiers.base import Notification, NotifyError
from blink_describer.storage import Database, PushSubscription

logger = logging.getLogger(__name__)

_GONE = {404, 410}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def generate_vapid_keys() -> tuple[str, str]:
    """(private key, public application server key), both base64url."""
    vapid = Vapid()
    vapid.generate_keys()
    private = vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
    return _b64url(private), public_key_from_private(_b64url(private))


def public_key_from_private(private_b64: str) -> str:
    vapid = Vapid.from_raw(private_b64.encode("ascii"))
    point = vapid.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return _b64url(point)


class WebPushNotifier:
    """Sends to the subscriptions stored in the database, or to a fixed list.

    The fixed list is for the watchdog, which must be able to warn while the SSD that
    holds the database is gone.
    """

    channel = "webpush"

    def __init__(
        self,
        config: WebConfig,
        db_path: Path | None,
        sender: Callable[..., object] = webpush,
        subscriptions: Sequence[PushSubscription] = (),
    ) -> None:
        private_key = os.environ.get(config.vapid_private_key_env)
        if not private_key:
            raise NotifyError(f"{config.vapid_private_key_env} is not set")
        self._vapid = Vapid.from_raw(private_key.encode("ascii"))
        self._subject = config.vapid_subject
        self._db_path = db_path
        self._fixed = list(subscriptions)
        self._send = sender

    def send(self, notification: Notification) -> None:
        if self._db_path is None:
            self._deliver(self._fixed, notification)
            return
        if not self._db_path.is_file():
            # Never create an empty database (e.g. on the SD card while the SSD is gone).
            raise NotifyError(f"database {self._db_path} not found")
        db = Database(self._db_path)
        try:
            subscriptions = db.push_subscriptions(notification.category)
            for endpoint in self._deliver(subscriptions, notification):
                logger.info("removing expired push subscription")
                db.remove_push_subscription(endpoint)
        finally:
            db.close()

    def _deliver(
        self, subscriptions: Sequence[PushSubscription], notification: Notification
    ) -> list[str]:
        """Send to every subscription; returns the endpoints the push service says are gone."""
        if not subscriptions:
            logger.info("no phone subscribed to notifications")
            return []
        payload = json.dumps(
            {
                "title": notification.title,
                "body": notification.message,
                "url": notification.click_url or "/",
                "tag": notification.tag or notification.click_url or notification.title,
                "renotify": not notification.silent,
                "image": notification.image_url,
                "urgent": notification.priority >= 5,
            },
            ensure_ascii=False,
        )
        delivered, gone, errors = 0, [], []
        for sub in subscriptions:
            try:
                self._send(
                    subscription_info={
                        "endpoint": sub.endpoint,
                        "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                    },
                    data=payload,
                    vapid_private_key=self._vapid,
                    vapid_claims={"sub": self._subject},
                    ttl=24 * 3600,
                    timeout=15,
                )
                delivered += 1
            except WebPushException as exc:
                status = getattr(exc.response, "status_code", None)
                if status in _GONE:
                    gone.append(sub.endpoint)
                else:
                    errors.append(f"{status}: {exc}")
        if errors and delivered == 0:
            raise NotifyError("; ".join(errors)[:500])
        for error in errors:
            logger.warning("push to one device failed: %s", error)
        return gone
