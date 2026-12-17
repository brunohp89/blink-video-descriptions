from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from blink_describer import gpu_agent
from blink_describer.config import GpuGuardConfig
from blink_describer.gpu_agent import (
    GpuQueryError,
    GpuStats,
    busy_matches,
    load_busy_list,
    parse_nvidia_smi,
)
from blink_describer.gpu_guard import GpuGuard

SMI_OUTPUT = "0, NVIDIA GeForce RTX 5080, 16303, 2100, 14203, 3\n"


# --- agent ------------------------------------------------------------------------------


def test_parse_nvidia_smi() -> None:
    [gpu] = parse_nvidia_smi(SMI_OUTPUT)
    assert gpu.name == "NVIDIA GeForce RTX 5080"
    assert (gpu.memory_free_mb, gpu.utilization_pct) == (14203, 3.0)


@pytest.mark.parametrize("text", ["", "0, x, 1, 2\n", "0, x, a, b, c, d\n"])
def test_parse_nvidia_smi_rejects_garbage(text: str) -> None:
    with pytest.raises(GpuQueryError):
        parse_nvidia_smi(text)


def test_busy_list(tmp_path: Path) -> None:
    path = tmp_path / "busy.txt"
    path.write_text("# games\nCyberpunk2077.exe  # heavy\n\nobs64.exe\n", encoding="utf-8")
    busy = load_busy_list(path)
    assert busy == ["Cyberpunk2077.exe", "obs64.exe"]
    assert busy_matches(busy, {"cyberpunk2077.exe", "explorer.exe"}) == ["Cyberpunk2077.exe"]
    assert load_busy_list(tmp_path / "missing.txt") == []


def test_sample_gpus_is_conservative(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = iter(
        [
            "0, GPU, 16000, 2000, 14000, 5\n",
            "0, GPU, 16000, 9000, 7000, 80\n",
            "0, GPU, 16000, 3000, 13000, 10\n",
        ]
    )
    monkeypatch.setattr(gpu_agent, "_run_nvidia_smi", lambda: next(outputs))
    [gpu] = gpu_agent.sample_gpus(samples=3, interval_s=0)
    assert gpu.memory_free_mb == 7000
    assert gpu.utilization_pct == 80


@pytest.fixture
def agent_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    stats = [GpuStats(0, "GPU", 16000, 2000, 14000, 4.0)]
    monkeypatch.setattr(gpu_agent, "sample_gpus", lambda: stats)
    monkeypatch.setattr(gpu_agent, "running_process_names", lambda: {"game.exe"})
    busy = tmp_path / "busy.txt"
    busy.write_text("Game.exe\n", encoding="utf-8")
    handler = gpu_agent._make_handler("s3cret-token-1234567", busy)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_agent_requires_token(agent_url: str) -> None:
    assert httpx.get(f"{agent_url}/status").status_code == 401
    bad = httpx.get(f"{agent_url}/status", headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401


def test_agent_status(agent_url: str) -> None:
    response = httpx.get(
        f"{agent_url}/status", headers={"Authorization": "Bearer s3cret-token-1234567"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["busy_processes"] == ["Game.exe"]
    assert payload["gpus"][0]["memory_free_mb"] == 14000


# --- guard ------------------------------------------------------------------------------


def _guard(payload: dict[str, Any] | None, status: int = 200, **overrides: Any) -> GpuGuard:
    def handler(request: httpx.Request) -> httpx.Response:
        if payload is None:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(status, content=json.dumps(payload))

    config = GpuGuardConfig.model_validate(
        {"url": "http://pc:8765/status", "token_env": None, **overrides}
    )
    return GpuGuard(config, client=httpx.Client(transport=httpx.MockTransport(handler)))


def _payload(util: float = 2, free: int = 14000, busy: list[str] | None = None) -> dict[str, Any]:
    gpu = {"index": 0, "utilization_pct": util, "memory_free_mb": free}
    return {"gpus": [gpu], "busy_processes": busy or []}


def test_guard_allows_idle_gpu() -> None:
    assert _guard(_payload()).check().allowed


@pytest.mark.parametrize(
    ("payload", "loaded", "reason"),
    [
        (_payload(busy=["Game.exe"]), True, "game running"),
        (_payload(util=95), True, "GPU busy"),
        (_payload(free=3000), False, "to load the model"),
        (_payload(free=500), True, "with the model loaded"),
    ],
)
def test_guard_denies_when_gaming(payload: dict[str, Any], loaded: bool, reason: str) -> None:
    verdict = _guard(payload).check(model_loaded=loaded)
    assert not verdict.allowed
    assert reason in verdict.reason


# Values measured on the RTX 5080 (2026-12-05).
@pytest.mark.parametrize(
    ("util", "free", "loaded", "allowed"),
    [
        (1, 11838, False, True),  # idle, nothing loaded
        (1, 4815, True, True),  # idle, Qwen3.5-9B loaded: must stay usable
        (1, 4815, None, True),  # same, LM Studio cannot tell: utilisation decides
        (87, 5696, False, False),  # The Witcher 3 running
        (2, 5696, False, False),  # The Witcher 3 paused: no room to load the model
    ],
)
def test_guard_on_measured_values(
    util: float, free: int, loaded: bool | None, allowed: bool
) -> None:
    assert _guard(_payload(util=util, free=free)).check(model_loaded=loaded).allowed is allowed


def test_guard_unreachable_policy() -> None:
    offline = _guard(None).check()
    assert not offline.allowed and not offline.reachable
    assert _guard({"error": "x"}, status=503).check().reachable
    assert not _guard(None).check().allowed
    assert _guard(None, on_unreachable="allow").check().allowed
    assert not _guard({"error": "x"}, status=503).check().allowed


def test_guard_gives_up_on_an_offline_pc_quickly() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, content=json.dumps(_payload()))

    config = GpuGuardConfig.model_validate({"url": "http://pc:8765/status", "token_env": None})
    GpuGuard(config, client=httpx.Client(transport=httpx.MockTransport(handler))).check()
    assert seen[0]["connect"] == 1.5 and seen[0]["read"] == 3.0
