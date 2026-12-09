"""Decides whether a described clip triggers a push notification."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time

from blink_describer.config import NotificationPolicyConfig
from blink_describer.describers.schema import ClipDescription


@dataclass(frozen=True)
class NotifyDecision:
    notify: bool
    reasons: tuple[str, ...]


def in_time_window(moment: time, start: time, end: time) -> bool:
    """True if ``moment`` is in [start, end), handling windows that wrap past midnight."""
    if start == end:
        return True
    if start < end:
        return start <= moment < end
    return moment >= start or moment < end


def decide(
    policy: NotificationPolicyConfig,
    *,
    people_outside: int,
    people_inside: int,
    has_vehicles: bool,
    has_animals: bool,
    package: bool,
    unusual: bool,
    recorded_at_local: datetime | None,
    nobody_home: bool = False,
) -> NotifyDecision:
    """Apply the notification policy to the facts of one clip.

    Works on plain values so the same logic scores both model output and the
    hand-written labels used in Phase 0a. ``nobody_home`` (presence detection) makes
    people inside notify at any hour.
    """
    reasons: list[str] = []
    if policy.on_people_outside and people_outside > 0:
        reasons.append("people_outside")
    if policy.on_vehicles and has_vehicles:
        reasons.append("vehicles")
    if policy.on_package and package:
        reasons.append("package")
    if policy.on_unusual and unusual:
        reasons.append("unusual")
    if policy.on_animals and has_animals:
        reasons.append("animals")
    if people_inside > 0:
        if nobody_home:
            reasons.append("people_inside_nobody_home")
        elif recorded_at_local is None:
            if policy.indoor_people_unknown_time == "notify":
                reasons.append("people_inside_unknown_time")
        elif in_time_window(
            recorded_at_local.time(), policy.indoor_people_from, policy.indoor_people_until
        ):
            reasons.append("people_inside_evening_night")
    return NotifyDecision(notify=bool(reasons), reasons=tuple(reasons))


def decide_for_description(
    policy: NotificationPolicyConfig,
    description: ClipDescription,
    recorded_at_local: datetime | None,
    nobody_home: bool = False,
) -> NotifyDecision:
    return decide(
        policy,
        people_outside=description.people_count,
        people_inside=description.people_indoor_visible,
        has_vehicles=bool(description.vehicles),
        has_animals=bool(description.animals),
        package=description.package,
        unusual=description.unusual,
        recorded_at_local=recorded_at_local,
        nobody_home=nobody_home,
    )
