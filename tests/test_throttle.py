from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from blink_describer.config import ThrottleConfig, ThrottleLimits, load_config
from blink_describer.describers.chain import DescriberChain
from blink_describer.rules.throttle import ClipThrottle
from tests.test_chain import QUIET, REQUEST, FakeDescriber

T0 = datetime(2026, 12, 7, 17, 0, 0, tzinfo=UTC)


def _at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_first_n_in_window_then_window_reopens() -> None:
    throttle = ClipThrottle(ThrottleConfig(window_s=600, max_clips=3))
    decisions = [throttle.check("Deck", _at(s)) for s in (0, 60, 120, 180, 400, 599)]
    assert [d.analyze for d in decisions] == [True, True, True, False, False, False]
    assert decisions[3].position == 4
    reopened = throttle.check("Deck", _at(600))
    assert reopened.analyze and reopened.position == 1
    assert reopened.window_start == _at(600)


def test_cameras_are_independent_and_overrides_apply() -> None:
    config = ThrottleConfig(
        window_s=600, max_clips=3, per_camera={"Deck": ThrottleLimits(window_s=300, max_clips=1)}
    )
    throttle = ClipThrottle(config)
    assert throttle.check("Deck", _at(0)).analyze
    assert not throttle.check("Deck", _at(10)).analyze
    assert throttle.check("Garage", _at(10)).analyze
    assert throttle.check("Deck", _at(300)).analyze


def test_disabled_never_throttles() -> None:
    throttle = ClipThrottle(ThrottleConfig(enabled=False, max_clips=1))
    assert all(throttle.check("Deck", _at(s)).analyze for s in range(5))


def test_throttled_clip_uses_only_local_describers() -> None:
    local = FakeDescriber("local", QUIET, local=True)
    lite = FakeDescriber("lite", QUIET)
    result = DescriberChain([local, lite]).describe(REQUEST, allow_cloud=False)
    assert result.path == "local:quiet > lite:throttled"
    assert not lite.calls


def test_example_config_throttle() -> None:
    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    assert config.throttle.limits_for("Deck").max_clips == 2
    assert config.throttle.limits_for("Garage").max_clips == 3
