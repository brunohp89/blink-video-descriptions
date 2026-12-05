from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from blink_describer.config import NotificationPolicyConfig
from blink_describer.describers.schema import parse_description
from blink_describer.rules.policy import decide, decide_for_description, in_time_window
from tests.conftest import VALID_JSON

NY = ZoneInfo("America/New_York")
POLICY = NotificationPolicyConfig()


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 5, hour, minute, tzinfo=NY)


def _indoor_only(when: datetime | None, policy: NotificationPolicyConfig = POLICY) -> bool:
    return decide(
        policy,
        people_outside=0,
        people_inside=1,
        has_vehicles=False,
        has_animals=False,
        package=False,
        unusual=False,
        recorded_at_local=when,
    ).notify


@pytest.mark.parametrize(
    ("moment", "expected"),
    [(time(17, 59), False), (time(18, 0), True), (time(23, 30), True), (time(5, 59), True)],
)
def test_wrapping_window(moment: time, expected: bool) -> None:
    assert in_time_window(moment, time(18, 0), time(6, 0)) is expected


def test_window_without_wrap() -> None:
    assert in_time_window(time(10, 0), time(9, 0), time(17, 0))
    assert not in_time_window(time(17, 0), time(9, 0), time(17, 0))


def test_indoor_people_only_in_evening_and_night() -> None:
    assert not _indoor_only(_at(11, 32))  # owner letting the dog out in the morning
    assert _indoor_only(_at(19, 6))
    assert _indoor_only(_at(2, 0))


def test_indoor_people_unknown_time_follows_policy() -> None:
    assert _indoor_only(None)
    skip = NotificationPolicyConfig(indoor_people_unknown_time="skip")
    assert not _indoor_only(None, skip)


@pytest.mark.parametrize(("on_animals", "expected"), [(True, True), (False, False)])
def test_animals_alone_follow_policy(on_animals: bool, expected: bool) -> None:
    decision = decide(
        NotificationPolicyConfig(on_animals=on_animals),
        people_outside=0,
        people_inside=0,
        has_vehicles=False,
        has_animals=True,
        package=False,
        unusual=False,
        recorded_at_local=_at(2, 0),
    )
    assert decision.notify is expected
    assert POLICY.on_animals  # default: animals notify


def test_outside_person_package_and_vehicle_reasons() -> None:
    decision = decide_for_description(POLICY, parse_description(VALID_JSON), _at(11, 0))
    assert decision.notify
    assert decision.reasons == ("people_outside", "vehicles", "package")
