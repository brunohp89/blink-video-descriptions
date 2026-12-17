"""LM Studio native REST API helpers (beyond the OpenAI-compatible endpoints)."""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

# v0 is documented with a "state" field but deprecated; v1 is current. Both are tried.
_MODEL_LIST_PATHS = ("/api/v0/models", "/api/v1/models")
_ID_FIELDS = ("id", "key", "model_key", "modelKey")


def server_root(openai_base_url: str) -> str:
    """``http://pc:1234/v1`` -> ``http://pc:1234``."""
    root = openai_base_url.rstrip("/")
    return root.removesuffix("/v1")


def parse_loaded_state(payload: object, model: str) -> bool | None:
    """Whether ``model`` is loaded according to a model-list response, None if unknown.

    Accepts the v0 shape (``data[].state == "loaded"``) and v1-like shapes that carry
    either ``state`` or a list of loaded instances.
    """
    entries: object = payload
    if isinstance(payload, dict):
        entries = payload.get("data", payload.get("models"))
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if model not in {entry.get(field) for field in _ID_FIELDS}:
            continue
        state = entry.get("state")
        if isinstance(state, str):
            return state == "loaded"
        instances = entry.get("loaded_instances", entry.get("loadedInstances"))
        if isinstance(instances, list):
            return bool(instances)
        return None
    return None


def model_loaded(
    client: httpx.Client,
    openai_base_url: str,
    model: str,
    api_key: str | None,
    timeout_s: float | httpx.Timeout,
) -> bool | None:
    """Ask LM Studio whether ``model`` is in memory. None when the server cannot tell."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    root = server_root(openai_base_url)
    for path in _MODEL_LIST_PATHS:
        try:
            response = client.get(f"{root}{path}", headers=headers, timeout=timeout_s)
            response.raise_for_status()
            state = parse_loaded_state(response.json(), model)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # The PC is off or unreachable: the other path is on the same server.
            logger.debug("LM Studio unreachable: %s", exc)
            return None
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("LM Studio %s unavailable: %s", path, exc)
            continue
        if state is not None:
            return state
    return None
