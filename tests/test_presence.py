from __future__ import annotations

import ipaddress
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from blink_describer.config import NotificationPolicyConfig, PresenceConfig
from blink_describer.describers.chain import DescriberChain
from blink_describer.presence import (
    PresenceIndex,
    PresenceMonitor,
    arp_request,
    mac_bytes,
    parse_arp,
    presence_at,
    scan_targets,
    stays,
)
from blink_describer.rules.policy import decide
from blink_describer.storage import Database
from tests.test_chain import INSIDE_ONLY, TAMPERING, FakeDescriber, _request_at

T0 = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
BRUNO, WIFE = "aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"


def _config(**updates: object) -> PresenceConfig:
    base: dict[str, object] = {"phones": {"Bruno": BRUNO, "Moglie": WIFE}}
    base.update(updates)
    return PresenceConfig.model_validate(base)


def test_config_normalises_and_checks_macs() -> None:
    cfg = PresenceConfig.model_validate({"phones": {"Bruno": "AA-BB-CC-DD-EE-01"}})
    assert cfg.phones == {"Bruno": BRUNO} and cfg.mode == "observe"
    with pytest.raises(ValidationError):
        PresenceConfig.model_validate({"phones": {"Bruno": "not-a-mac"}})


def test_arp_frame_round_trip() -> None:
    frame = arp_request(mac_bytes(BRUNO), socket.inet_aton("192.168.0.35"), b"\xc0\xa8\x00\x17")
    assert len(frame) == 42 and frame[:6] == b"\xff" * 6
    assert parse_arp(frame) == (BRUNO, "192.168.0.35")
    assert parse_arp(frame[:30]) is None
    assert parse_arp(frame[:12] + b"\x08\x00" + frame[14:]) is None  # not ARP


def test_scan_targets_skip_own_address_and_cap_large_subnets() -> None:
    targets = scan_targets(ipaddress.IPv4Interface("192.168.0.35/24"))
    assert len(targets) == 253 and ipaddress.IPv4Address("192.168.0.35") not in targets
    assert len(scan_targets(ipaddress.IPv4Interface("10.1.2.3/16"))) == 253


def test_monitor_records_scans_and_presence_queries(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    cfg = _config()
    answers = [{BRUNO: "192.168.0.20", "11:22:33:44:55:66": "192.168.0.9"}, {}, {}]
    clock = [T0, T0 + timedelta(minutes=10), T0 + timedelta(minutes=40)]
    monitor = PresenceMonitor(cfg, db, probe=lambda: answers.pop(0), now=lambda: clock[0])
    assert monitor.scan_once() == ("Bruno",)
    for _ in range(2):
        clock.pop(0)
        assert monitor.scan_once() == ()

    assert presence_at(db, cfg, T0 + timedelta(minutes=5)) is True
    assert presence_at(db, cfg, T0 + timedelta(minutes=19)) is True  # within the grace
    assert presence_at(db, cfg, T0 + timedelta(minutes=38)) is False
    assert presence_at(db, cfg, T0 - timedelta(hours=3)) is None  # no scans: unknown

    scans = db.presence_scans(T0 - timedelta(hours=1), T0 + timedelta(hours=1))
    index = PresenceIndex(scans, cfg)
    for minutes in (5, 19, 38):
        moment = T0 + timedelta(minutes=minutes)
        assert index.at(moment) == presence_at(db, cfg, moment)
    assert index.at(T0 - timedelta(hours=3)) is None


def test_stays_merge_sightings_within_the_grace() -> None:
    minute = timedelta(minutes=1)
    scans = [
        (T0, ("Bruno",)),
        (T0 + 5 * minute, ("Bruno",)),
        (T0 + 60 * minute, ()),
        (T0 + 90 * minute, ("Bruno", "Moglie")),
    ]
    grace = timedelta(minutes=20)
    out = stays(scans, "Bruno", grace, now=T0 + 95 * minute)
    assert [(s.start, s.end) for s in out] == [(T0, T0 + 5 * minute), (T0 + 90 * minute, None)]
    assert stays(scans, "Moglie", grace, now=T0 + 200 * minute)[0].end == T0 + 90 * minute


def test_monitor_survives_probe_errors(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    calls = []

    def broken() -> dict[str, str]:
        calls.append(1)
        raise PermissionError("raw socket needs root")

    monitor = PresenceMonitor(_config(scan_interval_s=15), db, probe=broken)
    monitor.run(stop=lambda: len(calls) >= 1)
    assert calls == [1]


def test_policy_people_inside_notify_when_nobody_home() -> None:
    def at_noon(nobody_home: bool) -> tuple[str, ...]:
        return decide(
            NotificationPolicyConfig(),
            people_outside=0,
            people_inside=1,
            has_vehicles=False,
            has_animals=False,
            package=False,
            unusual=False,
            recorded_at_local=datetime(2026, 12, 9, 12, 0),
            nobody_home=nobody_home,
        ).reasons

    assert at_noon(nobody_home=False) == ()
    assert at_noon(nobody_home=True) == ("people_inside_nobody_home",)


def test_chain_stops_on_people_inside_when_someone_home() -> None:
    lite, hydro = FakeDescriber("lite", INSIDE_ONLY), FakeDescriber("hydro", TAMPERING)
    chain = DescriberChain([lite, hydro], stop_when_home=True, notify_indoor_when_away=True)
    home = chain.describe(_request_at(11), someone_home=True)
    assert home.path == "lite:home" and not hydro.calls

    away = chain.describe(_request_at(11), someone_home=False)  # notifies: stops too
    assert away.path == "lite:found" and not hydro.calls

    unknown = chain.describe(_request_at(11), someone_home=None)  # as before presence
    assert unknown.path == "lite:no-notify > hydro:found" and len(hydro.calls) == 1


def test_chain_ignores_presence_when_not_enabled() -> None:
    lite, hydro = FakeDescriber("lite", INSIDE_ONLY), FakeDescriber("hydro", TAMPERING)
    result = DescriberChain([lite, hydro]).describe(_request_at(11), someone_home=True)
    assert result.path == "lite:no-notify > hydro:found"


def test_empty_clips_stop_by_day_when_someone_home() -> None:
    from tests.test_chain import QUIET

    def path(hour: int, someone_home: bool | None) -> str:
        lite, hydro = FakeDescriber("lite", QUIET), FakeDescriber("hydro", QUIET)
        chain = DescriberChain([lite, hydro], stop_when_home=True, notify_indoor_when_away=True)
        return chain.describe(_request_at(hour), someone_home=someone_home).path

    assert path(11, True) == "lite:home"  # day, someone home: no Hydrogen
    assert path(22, True) == "lite:quiet > hydro:quiet"  # night: goes on
    assert path(11, False) == "lite:quiet > hydro:quiet"  # nobody home: goes on
    assert path(11, None) == "lite:quiet > hydro:quiet"  # presence unknown: as before


def test_local_model_always_hands_on_to_the_first_cloud_describer() -> None:
    from tests.test_chain import QUIET

    qwen = FakeDescriber("qwen", QUIET, local=True)
    lite, hydro = FakeDescriber("lite", INSIDE_ONLY), FakeDescriber("hydro", QUIET)
    chain = DescriberChain([qwen, lite, hydro], stop_when_home=True, notify_indoor_when_away=True)
    result = chain.describe(_request_at(11), someone_home=True)
    assert result.path == "qwen:quiet > lite:home" and not hydro.calls
