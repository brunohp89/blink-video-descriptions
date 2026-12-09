"""GPU status agent for the gaming PC.

The Raspberry Pi asks this agent before every local LLM call, and skips local inference
(falling back to the cloud) while a game runs, the GPU is busy or VRAM is short. This
keeps the describer from causing lag during gaming sessions.

Run on the gaming PC, from the repository folder::

    uv run python -m blink_describer.gpu_agent

``GET /status`` with ``Authorization: Bearer <GPU_AGENT_TOKEN>`` returns::

    {"gpus": [{"index": 0, "name": "...", "memory_total_mb": 16303, "memory_used_mb": 2100,
               "memory_free_mb": 14203, "utilization_pct": 3.0}],
     "busy_processes": ["Cyberpunk2077.exe"], "sampled_at": "2026-12-05T18:00:00+00:00"}

Only the names of running processes listed in the busy list are reported, never the
full process list. Standard library only, apart from ``python-dotenv`` for ``.env``.
"""

from __future__ import annotations

import argparse
import csv
import hmac
import io
import json
import logging
import logging.handlers
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

logger = logging.getLogger("gpu_agent")

TOKEN_ENV = "GPU_AGENT_TOKEN"
DEFAULT_PORT = 8765
_NVIDIA_SMI_QUERY = "index,name,memory.total,memory.used,memory.free,utilization.gpu"


class GpuQueryError(RuntimeError):
    """nvidia-smi is missing or returned unusable output."""


# Windows: run nvidia-smi/tasklist without flashing a console window (pythonw.exe).
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class GpuStats:
    index: int
    name: str
    memory_total_mb: int
    memory_used_mb: int
    memory_free_mb: int
    utilization_pct: float


def parse_nvidia_smi(text: str) -> list[GpuStats]:
    """Parse ``nvidia-smi --query-gpu=... --format=csv,noheader,nounits`` output."""
    gpus: list[GpuStats] = []
    for row in csv.reader(io.StringIO(text)):
        if not row or not "".join(row).strip():
            continue
        if len(row) != 6:
            raise GpuQueryError(f"unexpected nvidia-smi row: {row!r}")
        index, name, total, used, free, util = (field.strip() for field in row)
        try:
            gpus.append(
                GpuStats(
                    index=int(index),
                    name=name,
                    memory_total_mb=int(float(total)),
                    memory_used_mb=int(float(used)),
                    memory_free_mb=int(float(free)),
                    utilization_pct=float(util),
                )
            )
        except ValueError as exc:
            raise GpuQueryError(f"non-numeric nvidia-smi values: {row!r}") from exc
    if not gpus:
        raise GpuQueryError("nvidia-smi reported no GPU")
    return gpus


def _run_nvidia_smi() -> str:
    try:
        completed = subprocess.run(
            [
                "nvidia-smi",
                f"--query-gpu={_NVIDIA_SMI_QUERY}",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            creationflags=_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise GpuQueryError("nvidia-smi not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GpuQueryError("nvidia-smi timed out") from exc
    if completed.returncode != 0:
        raise GpuQueryError(f"nvidia-smi failed: {completed.stderr.strip()[-300:]}")
    return completed.stdout


def sample_gpus(samples: int = 3, interval_s: float = 0.3) -> list[GpuStats]:
    """Sample several times: peak utilisation and minimum free VRAM (conservative)."""
    readings = [parse_nvidia_smi(_run_nvidia_smi())]
    for _ in range(samples - 1):
        time.sleep(interval_s)
        readings.append(parse_nvidia_smi(_run_nvidia_smi()))
    merged: list[GpuStats] = []
    for gpu in readings[-1]:
        same = [g for reading in readings for g in reading if g.index == gpu.index]
        worst_free = min(same, key=lambda g: g.memory_free_mb)
        merged.append(
            GpuStats(
                index=gpu.index,
                name=gpu.name,
                memory_total_mb=gpu.memory_total_mb,
                memory_used_mb=worst_free.memory_used_mb,
                memory_free_mb=worst_free.memory_free_mb,
                utilization_pct=max(g.utilization_pct for g in same),
            )
        )
    return merged


def running_process_names() -> set[str]:
    """Lower-cased names of running processes (Windows ``tasklist`` or Linux ``/proc``)."""
    if sys.platform == "win32":
        completed = subprocess.run(
            ["tasklist", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            creationflags=_NO_WINDOW,
        )
        return {row[0].lower() for row in csv.reader(io.StringIO(completed.stdout)) if row}
    names: set[str] = set()
    for comm in Path("/proc").glob("[0-9]*/comm"):
        try:
            names.add(comm.read_text().strip().lower())
        except OSError:
            continue
    return names


def load_busy_list(path: Path) -> list[str]:
    """One executable name per line (e.g. ``Cyberpunk2077.exe``); ``#`` starts a comment."""
    if not path.exists():
        return []
    entries: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry:
            entries.append(entry)
    return entries


def busy_matches(busy_list: Sequence[str], running: set[str]) -> list[str]:
    return [name for name in busy_list if name.lower() in running]


def build_status(busy_list: Sequence[str]) -> dict[str, Any]:
    return {
        "gpus": [asdict(gpu) for gpu in sample_gpus()],
        "busy_processes": busy_matches(busy_list, running_process_names()),
        "sampled_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def _make_handler(token: str, busy_list_path: Path) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "blink-gpu-agent/1"

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path.rstrip("/") != "/status":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            supplied = self.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            try:
                status = build_status(load_busy_list(busy_list_path))
            except (GpuQueryError, OSError, subprocess.SubprocessError) as exc:
                logger.error("status failed: %s", exc)
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, status)

        def log_message(self, format: str, *args: object) -> None:
            logger.info("%s %s", self.address_string(), format % args)

    return Handler


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GPU status agent for the gaming PC.")
    parser.add_argument("--host", default="0.0.0.0", help="bind address (default: all)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument(
        "--busy-list",
        type=Path,
        default=Path("gpu_agent_busy.txt"),
        help="file with game executables, one per line (re-read on every request)",
    )
    parser.add_argument("--print", action="store_true", help="print one status and exit")
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="also log here (1 MB, 3 backups); used when started without a console",
    )
    args = parser.parse_args(argv)
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # None under pythonw.exe (no console)
        handlers.append(logging.StreamHandler())
    if args.log_file is not None:
        handlers.append(
            logging.handlers.RotatingFileHandler(
                args.log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
        )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers or [logging.NullHandler()],
    )

    if args.print:
        print(json.dumps(build_status(load_busy_list(args.busy_list)), indent=2))
        return 0

    if args.env_file.exists():
        load_dotenv(args.env_file)
    token = os.environ.get(TOKEN_ENV, "")
    if len(token) < 16:
        logger.error("%s must be set (16+ characters) in the environment or .env", TOKEN_ENV)
        return 2

    server = ThreadingHTTPServer((args.host, args.port), _make_handler(token, args.busy_list))
    logger.info("listening on %s:%d, busy list: %s", args.host, args.port, args.busy_list)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
