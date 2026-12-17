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
    # False when the agent could not be reached at all (PC off or asleep).
    reachable: bool = True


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
        self._timeout = httpx.Timeout(config.timeout_s, connect=config.connect_timeout_s)
        self._client = client or httpx.Client(timeout=self._timeout)
        self._headers = headers

    def _unreachable(self, why: str, offline: bool = False) -> GpuVerdict:
        allowed = self._config.on_unreachable == "allow"
        action = "allowing" if allowed else "denying"
        reason = f"GPU agent unavailable ({why}), {action} local inference"
        return GpuVerdict(allowed, reason, reachable=not offline)

    def check(self, model_loaded: bool | None = None) -> GpuVerdict:
        """Decide whether local inference may run now.

        ``model_loaded`` changes the VRAM rule: a model already in VRAM only needs a
        small margin, while loading it needs room for its weights. When unknown (None)
        the smaller margin is used and GPU utilisation stays the main signal.
        """
        cfg = self._config
        try:
            response = self._client.get(cfg.url, headers=self._headers, timeout=self._timeout)
            response.raise_for_status()
            payload: dict[str, Any] = response.json()
        except httpx.HTTPStatusError as exc:
            return self._unreachable(f"HTTP {exc.response.status_code}")
        except httpx.TransportError as exc:
            return self._unreachable(type(exc).__name__, offline=True)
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
        if model_loaded is False:
            required, why = cfg.min_free_vram_mb, "to load the model"
        else:
            required, why = cfg.min_free_vram_loaded_mb, "with the model loaded"
        if free_mb < required:
            return GpuVerdict(False, f"low free VRAM: {free_mb} MB < {required} MB {why}")
        loaded = {True: "loaded", False: "not loaded", None: "load state unknown"}[model_loaded]
        return GpuVerdict(True, f"GPU idle: {util:.0f}% util, {free_mb} MB free, model {loaded}")
