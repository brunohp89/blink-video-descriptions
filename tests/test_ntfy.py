from __future__ import annotations

import base64
from pathlib import Path

import httpx
import pytest

from blink_describer.config import NtfyConfig
from blink_describer.notifiers.base import Notification, NotifyError
from blink_describer.notifiers.ntfy import NtfyNotifier, encode_header


def _notifier(seen: list[httpx.Request], status: int = 200) -> NtfyNotifier:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, text="{}")

    config = NtfyConfig(server="http://pi:2586/", topic="blink", token_env=None)
    return NtfyNotifier(config, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_encode_header() -> None:
    assert encode_header("Deck 20:15") == "Deck 20:15"
    encoded = encode_header("Un cane è sulla terrazza")
    assert encoded.startswith("=?UTF-8?B?") and encoded.endswith("?=")
    assert base64.b64decode(encoded[10:-2]).decode() == "Un cane è sulla terrazza"


def test_attachment_is_put_with_headers(tmp_path: Path) -> None:
    thumb = tmp_path / "clip.jpg"
    thumb.write_bytes(b"\xff\xd8jpeg")
    seen: list[httpx.Request] = []
    _notifier(seen).send(
        Notification("Deck 20:15", "Un cane è sulla terrazza.", thumb, 4, ("dog",))
    )
    request = seen[0]
    assert request.method == "PUT" and str(request.url) == "http://pi:2586/blink"
    assert request.content == b"\xff\xd8jpeg"
    assert request.headers["Filename"] == "clip.jpg"
    assert request.headers["Priority"] == "4" and request.headers["Tags"] == "dog"
    assert request.headers["Message"].startswith("=?UTF-8?B?")


def test_text_only_is_post_and_errors_raise() -> None:
    seen: list[httpx.Request] = []
    _notifier(seen).send(Notification("Garage", "Un'auto entra nel garage."))
    assert seen[0].method == "POST"
    assert seen[0].content.decode() == "Un'auto entra nel garage."
    with pytest.raises(NotifyError, match="HTTP 403"):
        _notifier([], status=403).send(Notification("t", "m"))
