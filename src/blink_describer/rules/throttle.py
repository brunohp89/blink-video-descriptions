"""Per-camera throttle for paid analysis during bursts of clips.

When someone works outside, a camera can produce many clips in a few minutes. Per
camera, a window opens at the first clip and lasts ``window_s`` seconds: the first
``max_clips`` clips in it are analysed normally, the following ones are "throttled".
After ``window_s`` the next clip opens a new window and is analysed again.

Throttled clips are never dropped: they are archived and listed like any other. With
``applies_to: cloud`` (default) they can still be described by the free local model
when the gaming PC is available; only paid cloud calls are skipped. With ``all`` they
get no description at all.

Times are recording times from the clip names, so late or out-of-order ingestion
does not change the result.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from blink_describer.config import ThrottleConfig, ThrottleLimits


@dataclass(frozen=True)
class ThrottleDecision:
    analyze: bool
    camera: str
    window_start: datetime
    position: int  # 1-based position of this clip in its window
    limits: ThrottleLimits

    @property
    def reason(self) -> str:
        state = "analyse" if self.analyze else "throttled"
        return (
            f"{state}: clip {self.position} in the {self.limits.window_s} s window of "
            f"{self.camera} opened at {self.window_start:%H:%M:%S} "
            f"(max {self.limits.max_clips})"
        )


@dataclass
class _Window:
    start: datetime
    count: int


class ClipThrottle:
    def __init__(self, config: ThrottleConfig) -> None:
        self._config = config
        self._windows: dict[str, _Window] = {}

    def check(self, camera: str | None, recorded_at: datetime) -> ThrottleDecision:
        key = camera or "unknown"
        limits = self._config.limits_for(key)
        window = self._windows.get(key)
        if window is None or recorded_at - window.start >= timedelta(seconds=limits.window_s):
            window = _Window(start=recorded_at, count=0)
            self._windows[key] = window
        window.count += 1
        return ThrottleDecision(
            analyze=not self._config.enabled or window.count <= limits.max_clips,
            camera=key,
            window_start=window.start,
            position=window.count,
            limits=limits,
        )
