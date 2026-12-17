from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from blink_describer.lmstudio import model_loaded, parse_loaded_state, server_root

MODEL = "qwen/qwen3.5-9b"


def test_server_root() -> None:
    assert server_root("http://10.5.0.2:1234/v1") == "http://10.5.0.2:1234"
    assert server_root("http://pc:1234/v1/") == "http://pc:1234"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"data": [{"id": MODEL, "state": "loaded"}]}, True),
        ({"data": [{"id": MODEL, "state": "not-loaded"}]}, False),
        ({"models": [{"key": MODEL, "loaded_instances": [{"id": "x"}]}]}, True),
        ({"models": [{"key": MODEL, "loaded_instances": []}]}, False),
        ({"data": [{"id": "other", "state": "loaded"}]}, None),
        ({"data": [{"id": MODEL}]}, None),
        ({"unexpected": True}, None),
    ],
)
def test_parse_loaded_state(payload: Any, expected: bool | None) -> None:
    assert parse_loaded_state(payload, MODEL) is expected


def _client(routes: dict[str, Any], seen: list[httpx.Request]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path in routes:
            return httpx.Response(200, content=json.dumps(routes[request.url.path]))
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_model_loaded_falls_back_to_v1_and_sends_token() -> None:
    seen: list[httpx.Request] = []
    routes = {"/api/v1/models": {"models": [{"key": MODEL, "loaded_instances": [{}]}]}}
    assert model_loaded(_client(routes, seen), "http://pc:1234/v1", MODEL, "tok", 2) is True
    assert [r.url.path for r in seen] == ["/api/v0/models", "/api/v1/models"]
    assert seen[0].headers["authorization"] == "Bearer tok"


def test_model_loaded_unknown_when_server_cannot_tell() -> None:
    assert model_loaded(_client({}, []), "http://pc:1234/v1", MODEL, None, 2) is None


def test_model_loaded_asks_an_offline_pc_once() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        raise httpx.ConnectTimeout("no answer", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert model_loaded(client, "http://pc:1234/v1", MODEL, None, 2) is None
    assert calls == ["/api/v0/models"]
