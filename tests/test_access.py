from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from blink_describer.access import (
    STATUS_KEY,
    AccessEvent,
    AccessMonitor,
    SystemView,
    network,
    parse_connected,
    parse_journal_json,
    parse_listening,
    parse_ssh,
    parse_teamviewer,
)
from blink_describer.config import load_config
from blink_describer.notifiers.base import Notification
from blink_describer.storage import Database

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
NY = ZoneInfo("America/New_York")


@dataclass
class FakeNotifier:
    channel: str = "fake"
    sent: list[Notification] = field(default_factory=list)

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)


def test_network_labels() -> None:
    assert network("192.168.0.20") == "rete di casa"
    assert network("100.83.21.164") == "Meshnet/VPN"
    assert network("8.8.8.8") == "Internet"
    assert network("::ffff:10.0.0.2") == "rete di casa"
    assert network("127.0.0.1") == "questo Pi"
    assert network("boh") == ""


def test_parse_ssh() -> None:
    lines = [
        "Accepted password for bruno from 100.83.21.164 port 40726 ssh2",
        "Invalid user admin from 45.1.2.3 port 5555",
        "Failed password for invalid user admin from 45.1.2.3 port 5555 ssh2",  # same try
        "Failed password for root from 45.1.2.3 port 5556 ssh2",
        "Accepted publickey for bruno from 192.168.0.20 port 5000 ssh2: ED25519 SHA256:x",
        "pam_unix(sshd:session): session opened for user bruno",
    ]
    events = parse_ssh((T0, line) for line in lines)
    assert [(e.ok, e.who, e.origin, e.detail) for e in events] == [
        (True, "bruno", "100.83.21.164", "password"),
        (False, "admin", "45.1.2.3", "utente inesistente"),
        (False, "root", "45.1.2.3", "password"),
        (True, "bruno", "192.168.0.20", "publickey"),
    ]
    journal = "\n".join(
        [
            json.dumps({"__REALTIME_TIMESTAMP": "1765465200000000", "MESSAGE": "hi"}),
            "not json",
            json.dumps({"__REALTIME_TIMESTAMP": "1765465200000000", "MESSAGE": [1, 2]}),
        ]
    )
    assert parse_journal_json(journal) == [(datetime(2025, 12, 11, 15, 0, tzinfo=UTC), "hi")]


def test_parse_teamviewer() -> None:
    text = (
        "\n257095442\tbr\t11-12-2026 01:30:58\t11-12-2026 01:34:38\tbruno\tRemoteControl\t\t\n"
        "964226704\tpc\t11-12-2026 09:00:00\t\tbruno\tFileTransfer\t\t\n"
        "garbage line\n"
    )
    events = parse_teamviewer(text, NY)
    assert [(e.origin, e.who, e.detail) for e in events] == [
        ("257095442", "br", "RemoteControl, fino alle 20:34"),  # UTC in the log
        ("964226704", "pc", "FileTransfer, in corso"),
    ]
    assert events[0].at == datetime(2026, 12, 11, 1, 30, 58, tzinfo=UTC)


def test_parse_ports() -> None:
    listening = parse_listening(
        'LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=6))\n'
        'LISTEN 0 128 [::]:22 [::]:* users:(("sshd",pid=1,fd=7))\n'
        'LISTEN 0 128 127.0.0.1:8080 0.0.0.0:* users:(("python",pid=2,fd=3))\n'
        'LISTEN 0 128 100.114.217.106:49111 0.0.0.0:* users:(("nordfileshare",pid=3,fd=20))\n'
    )
    assert listening == [
        {"port": 22, "label": "SSH", "everywhere": True},
        {"port": 49111, "label": "nordfileshare", "everywhere": False, "only": "Meshnet/VPN"},
    ]
    connected = parse_connected(
        "0 0 127.0.0.1:5939 127.0.0.1:51164\n"
        "0 1172 100.114.217.106:22 100.83.21.164:40726\n"
        "0 0 100.114.217.106:22 100.83.21.164:40800\n"  # a second session, same address
        "0 0 192.168.0.35:36700 160.79.104.10:443\n",
        [22, 49111],
    )
    assert connected == [{"label": "SSH", "peer": "100.83.21.164", "network": "Meshnet/VPN"}]


def _monitor(tmp_path: Path, view: list[SystemView], clock: list[datetime]):
    db = Database(tmp_path / "db.sqlite")
    notifier = FakeNotifier()

    def reader(since: datetime, tz: tzinfo) -> SystemView:
        return view[0]

    monitor = AccessMonitor(
        load_config(ROOT / "config.example.yaml"), db, [notifier], now=lambda: clock[0],
        reader=reader,
    )  # fmt: skip
    return db, notifier, monitor


def _ssh(at: datetime, ok: bool, ip: str, who: str = "bruno") -> AccessEvent:
    return AccessEvent(at, "ssh", ok, who, ip, "password")


def test_first_run_is_baseline_then_new_origins_alert(tmp_path: Path) -> None:
    old = [_ssh(T0 - timedelta(hours=5), True, "100.83.21.164")]
    tv = [
        AccessEvent(T0 - timedelta(days=30), "teamviewer", True, "br", "257095442", "x"),
        AccessEvent(T0 - timedelta(hours=3), "teamviewer", True, "br", "257095442", "x"),
    ]
    view = [SystemView(old, tv, [], [])]
    clock = [T0]
    db, notifier, monitor = _monitor(tmp_path, view, clock)

    monitor.check()
    assert notifier.sent == []  # what was already there is taken as known
    status = json.loads(db.get_setting(STATUS_KEY) or "{}")
    assert [(x["via"], x["new"]) for x in status["logins"]] == [
        ("teamviewer", False),
        ("ssh", False),
    ]

    clock[0] = T0 + timedelta(minutes=2)
    monitor.check()  # less than 5 minutes: nothing read
    clock[0] = T0 + timedelta(minutes=10)
    view[0] = SystemView(
        [*old, _ssh(T0 + timedelta(minutes=6), True, "100.83.21.164"),
         _ssh(T0 + timedelta(minutes=7), True, "203.0.113.9", "root")],
        [*tv, AccessEvent(T0 + timedelta(minutes=8), "teamviewer", True, "x", "111222333", "y")],
        [], [],
    )  # fmt: skip
    db.add_web_login(T0 + timedelta(minutes=9), True, "198.51.100.7", "IT", "me@example.com")
    monitor.check()
    titles = [n.title for n in notifier.sent]
    assert titles == [
        "Nuovo accesso SSH",
        "Nuovo accesso TeamViewer",
        "Nuovo accesso all'app",
        "Nuovo accesso all'app",
    ]
    assert "203.0.113.9 (Internet)" in notifier.sent[0].message
    assert all(n.category == "security" for n in notifier.sent)
    status = json.loads(db.get_setting(STATUS_KEY) or "{}")
    assert [(x["origin"], x["new"]) for x in status["logins"][:3]] == [
        ("198.51.100.7", True),
        ("111222333", True),
        ("203.0.113.9", True),
    ]

    clock[0] = T0 + timedelta(minutes=20)
    monitor.check()  # the same events again: no second push
    assert len(notifier.sent) == 4


def test_repeated_failures_alert_once(tmp_path: Path) -> None:
    clock = [T0]
    view = [SystemView([], None, [], [])]
    db, notifier, monitor = _monitor(tmp_path, view, clock)
    monitor.check()  # baseline with nothing in it

    clock[0] = T0 + timedelta(minutes=10)
    view[0] = SystemView(
        [_ssh(T0 + timedelta(minutes=i), False, "45.1.2.3", "root") for i in range(6)]
        + [_ssh(T0, False, "45.9.9.9", "admin")],
        None, [], [],
    )  # fmt: skip
    for i in range(3):
        db.add_web_login(T0 + timedelta(minutes=i), False, "198.51.100.7", "FR")
    monitor.check()
    assert [n.title for n in notifier.sent] == [
        "Tentativi di accesso SSH",
        "Password dell'app sbagliata",
    ]
    assert "6 accessi SSH falliti" in notifier.sent[0].message
    status = json.loads(db.get_setting(STATUS_KEY) or "{}")
    assert status["failures"]["ssh_24h"] == 7 and status["failures"]["web_24h"] == 3
    assert status["failures"]["top"][0] == {
        "via": "ssh", "origin": "45.1.2.3", "count": 6, "network": "Internet"
    }  # fmt: skip
    assert status["teamviewer"] is False

    clock[0] = T0 + timedelta(minutes=20)
    monitor.check()
    assert len(notifier.sent) == 2  # one push per day, not one per check


def test_off_without_reader(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    monitor = AccessMonitor(load_config(ROOT / "config.example.yaml"), db, [], now=lambda: T0)
    monitor.check()
    assert db.get_setting(STATUS_KEY) is None
