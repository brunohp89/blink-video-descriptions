"""Client side of the GPU agent: decides whether local inference may run now."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

from blink_describer.config import GpuGuardConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GpuVerdict:
    allowed: bool
    reason: str


class GpuGuard:
    def __init__(self, config: GpuGuardConfig, client: httpx.Client | None = None) -> None:
        self._config = config
        headers: dict[str, str] = {}
        if config.token_env:
            token = os.environ.get(config.token_env)
            if token:
                headers["Authorization"] = f"Bearer {token}"
            else:
                logger.warning("GPU guard: %s is not set", config.token_env)
        self._client = client or httpx.Client(timeout=config.timeout_s)
        self._headers = headers

    def _unreachable(self, why: str) -> GpuVerdict:
        allowed = self._config.on_unreachable == "allow"
        action = "allowing" if allowed else "denying"
        return GpuVerdict(allowed, f"GPU agent unavailable ({why}), {action} local inference")

    def check(self) -> GpuVerdict:
        cfg = self._config
        try:
            response = self._client.get(cfg.url, headers=self._headers, timeout=cfg.timeout_s)
            response.raise_for_status()
            payload: dict[str, Any] = response.json()
        except httpx.HTTPStatusError as exc:
            return self._unreachable(f"HTTP {exc.response.status_code}")
        except (httpx.HTTPError, ValueError) as exc:
            return self._unreachable(type(exc).__name__)

        busy = payload.get("busy_processes") or []
        if busy:
            return GpuVerdict(False, f"game running: {', '.join(map(str, busy))}")

        gpu = next(
            (g for g in payload.get("gpus", []) if g.get("index") == cfg.gpu_index),
            None,
        )
        if gpu is None:
            return self._unreachable(f"GPU index {cfg.gpu_index} not reported")
        try:
            util = float(gpu["utilization_pct"])
            free_mb = int(gpu["memory_free_mb"])
        except (KeyError, TypeError, ValueError):
            return self._unreachable("malformed GPU stats")

        if util > cfg.max_gpu_util_pct:
            return GpuVerdict(False, f"GPU busy: {util:.0f}% > {cfg.max_gpu_util_pct:.0f}%")
        if free_mb < cfg.min_free_vram_mb:
            return GpuVerdict(False, f"low free VRAM: {free_mb} MB < {cfg.min_free_vram_mb} MB")
        return GpuVerdict(True, f"GPU idle: {util:.0f}% util, {free_mb} MB free")
