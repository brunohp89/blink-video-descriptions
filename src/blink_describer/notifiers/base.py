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
    image_url: str | None = None  # for channels that fetch the picture themselves
    # Notifications with the same tag replace each other on the phone (one per event).
    tag: str | None = None
    # Replace an earlier notification without sound or vibration.
    silent: bool = False
    # What kind of notification it is; phones can opt out of some (e.g. "digest").
    category: str | None = None


class Notifier(Protocol):
    channel: str

    def send(self, notification: Notification) -> None: ...
