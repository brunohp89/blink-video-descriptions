"""Push notifications through a (self-hosted) ntfy server.

With a thumbnail the request is a PUT whose body is the image file and whose headers
carry the other fields; without one it is a POST with the message as body. Header
values that are not ASCII (Italian accents) are RFC 2047 encoded, which ntfy decodes.
"""

from __future__ import annotations

import base64
import logging
import os

import httpx

from blink_describer.config import NtfyConfig
from blink_describer.notifiers.base import Notification, NotifyError

logger = logging.getLogger(__name__)


def encode_header(value: str) -> str:
    """ASCII values unchanged, anything else as an RFC 2047 base64 encoded-word."""
    one_line = " ".join(value.split())
    try:
        one_line.encode("ascii")
    except UnicodeEncodeError:
        encoded = base64.b64encode(one_line.encode("utf-8")).decode("ascii")
        return f"=?UTF-8?B?{encoded}?="
    return one_line


class NtfyNotifier:
    channel = "ntfy"

    def __init__(self, config: NtfyConfig, client: httpx.Client | None = None) -> None:
        self._config = config
        self._url = f"{config.server.rstrip('/')}/{config.topic}"
        self._client = client or httpx.Client(timeout=config.timeout_s)
        self._token = os.environ.get(config.token_env) if config.token_env else None
        if config.token_env and not self._token:
            logger.warning("ntfy: %s is not set, publishing without auth", config.token_env)

    def send(self, notification: Notification) -> None:
        headers = {
            "Title": encode_header(notification.title),
            "Priority": str(notification.priority),
        }
        if notification.tags:
            headers["Tags"] = ",".join(notification.tags)
        if notification.click_url:
            headers["Click"] = notification.click_url
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        try:
            if notification.attachment is not None and notification.attachment.exists():
                headers["Message"] = encode_header(notification.message)
                headers["Filename"] = notification.attachment.name
                response = self._client.put(
                    self._url, content=notification.attachment.read_bytes(), headers=headers
                )
            else:
                response = self._client.post(
                    self._url, content=notification.message.encode("utf-8"), headers=headers
                )
        except httpx.HTTPError as exc:
            raise NotifyError(f"ntfy unreachable: {type(exc).__name__}: {exc}") from exc
        if response.status_code >= 300:
            raise NotifyError(f"ntfy returned HTTP {response.status_code}: {response.text[:200]}")
