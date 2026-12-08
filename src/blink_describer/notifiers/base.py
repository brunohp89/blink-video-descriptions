"""Notifier protocol shared by push channels."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


class NotifyError(RuntimeError):
    """The notification could not be delivered (retry later)."""


@dataclass(frozen=True)
class Notification:
    title: str
    message: str
    attachment: Path | None = None
    priority: int = 3  # 1 (min) .. 5 (max)
    tags: tuple[str, ...] = field(default_factory=tuple)
    click_url: str | None = None


class Notifier(Protocol):
    channel: str

    def send(self, notification: Notification) -> None: ...
