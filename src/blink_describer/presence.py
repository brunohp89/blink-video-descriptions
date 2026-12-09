"""Presence: who is home, from the family phones seen on the home Wi-Fi.

Every ``scan_interval_s`` the Pi broadcasts an ARP "who has" for every address of its
own subnet and records which configured phones (by MAC address) answered. ARP works
below any VPN on the phone, and many Wi-Fi chips answer it while the phone sleeps;
a phone still counts as home for ``home_grace_min`` after its last answer, to cover
the scans it misses.

Needs root (raw socket); it runs as a thread of the pipeline service. The result is
used by the worker (``presence_at``) and shown in the web app's Diagnostica tab.
"""

from __future__ import annotations

import bisect
import fcntl
import ipaddress
import logging
import socket
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from blink_describer.config import PresenceConfig
from blink_describer.storage import Database, utc_now

logger = logging.getLogger(__name__)

ETH_P_ARP = 0x0806
BROADCAST = b"\xff" * 6
MAX_HOSTS = 1024  # larger subnets: only the /24 around our own address is scanned
KEEP_SCANS = timedelta(days=60)


# --- ARP ---------------------------------------------------------------------------


def mac_bytes(mac: str) -> bytes:
    return bytes.fromhex(mac.replace(":", ""))


def mac_text(raw: bytes) -> str:
    return ":".join(f"{b:02x}" for b in raw)


def arp_request(src_mac: bytes, src_ip: bytes, target_ip: bytes) -> bytes:
    """Ethernet broadcast frame carrying an ARP who-has for ``target_ip``."""
    ethernet = BROADCAST + src_mac + struct.pack("!H", ETH_P_ARP)
    arp = struct.pack("!HHBBH6s4s6s4s", 1, 0x0800, 6, 4, 1, src_mac, src_ip, b"\x00" * 6, target_ip)
    return ethernet + arp


def parse_arp(frame: bytes) -> tuple[str, str] | None:
    """(sender MAC, sender IP) of an ARP request or reply frame, else None."""
    if len(frame) < 42 or struct.unpack("!H", frame[12:14])[0] != ETH_P_ARP:
        return None
    htype, ptype, hlen, plen, _op = struct.unpack("!HHBBH", frame[14:22])
    if (htype, ptype, hlen, plen) != (1, 0x0800, 6, 4):
        return None
    return mac_text(frame[22:28]), socket.inet_ntoa(frame[28:32])


@dataclass(frozen=True)
class Interface:
    name: str
    mac: str
    network: ipaddress.IPv4Interface


SIOCGIFADDR = 0x8915
SIOCGIFNETMASK = 0x891B


def default_interface() -> str:
    """Interface of the default IPv4 route, from /proc/net/route."""
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        fields = line.split()
        if len(fields) > 3 and fields[1] == "00000000" and int(fields[3], 16) & 0x2:
            return fields[0]
    raise OSError("no default route: cannot pick the network interface")


def _ioctl_ipv4(sock: socket.socket, request: int, name: str) -> str:
    packed = fcntl.ioctl(sock.fileno(), request, struct.pack("256s", name[:15].encode()))
    return socket.inet_ntoa(packed[20:24])


def find_interface(name: str | None) -> Interface:
    name = name or default_interface()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            address = _ioctl_ipv4(sock, SIOCGIFADDR, name)
            netmask = _ioctl_ipv4(sock, SIOCGIFNETMASK, name)
        except OSError as exc:
            raise OSError(f"interface {name} has no IPv4 address: {exc}") from exc
    mac = Path(f"/sys/class/net/{name}/address").read_text().strip()
    return Interface(name, mac, ipaddress.IPv4Interface(f"{address}/{netmask}"))


def scan_targets(network: ipaddress.IPv4Interface) -> list[ipaddress.IPv4Address]:
    net = network.network
    if net.num_addresses > MAX_HOSTS:
        net = ipaddress.IPv4Interface(f"{network.ip}/24").network
    return [host for host in net.hosts() if host != network.ip]


class ArpProbe:
    """One ARP sweep of the local subnet: MAC -> IP of everything that answered."""

    def __init__(self, interface: str | None = None, listen_s: float = 4.0) -> None:
        self._interface = interface
        self._listen_s = listen_s

    def __call__(self) -> dict[str, str]:
        iface = find_interface(self._interface)
        src_mac, src_ip = mac_bytes(iface.mac), iface.network.ip.packed
        targets = scan_targets(iface.network)
        found: dict[str, str] = {}
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP)) as sock:
            sock.bind((iface.name, ETH_P_ARP))
            sock.settimeout(0.2)
            # Two sweeps: a sleeping phone sometimes misses the first request.
            for sweep in range(2):
                for target in targets:
                    sock.send(arp_request(src_mac, src_ip, target.packed))
                self._collect(sock, found, iface.mac, self._listen_s / 2 if sweep == 0 else 0)
            self._collect(sock, found, iface.mac, self._listen_s / 2)
        return found

    @staticmethod
    def _collect(sock: socket.socket, found: dict[str, str], own_mac: str, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            try:
                parsed = parse_arp(sock.recv(128))
            except TimeoutError:
                parsed = None
            if parsed is not None and parsed[0] != own_mac and parsed[1] != "0.0.0.0":
                found[parsed[0]] = parsed[1]
            if time.monotonic() >= deadline:
                return


# --- monitor -----------------------------------------------------------------------


Probe = Callable[[], Mapping[str, str]]


class PresenceMonitor:
    def __init__(
        self,
        config: PresenceConfig,
        db: Database,
        probe: Probe | None = None,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._config = config
        self._db = db
        self._probe = probe or ArpProbe(config.interface)
        self._now = now
        self._by_mac = {mac: name for name, mac in config.phones.items()}
        self._home: dict[str, bool] = {}
        self._last_seen: dict[str, datetime] = {}
        self._last_prune: datetime | None = None

    def scan_once(self) -> tuple[str, ...]:
        found = self._probe()
        now = self._now()
        seen = tuple(sorted(self._by_mac[mac] for mac in found if mac in self._by_mac))
        self._db.add_presence_scan(now, seen)
        grace = timedelta(minutes=self._config.home_grace_min)
        for name in self._config.phones:
            if name in seen:
                self._last_seen[name] = now
            last = self._last_seen.get(name)
            home = last is not None and now - last <= grace
            if self._home.get(name) != home:
                logger.info("presence: %s %s", name, "home" if home else "away")
                self._home[name] = home
        if self._last_prune is None or now - self._last_prune > timedelta(days=1):
            self._db.prune_presence(now - KEEP_SCANS)
            self._last_prune = now
        return seen

    def run(self, stop: Callable[[], bool]) -> None:
        logger.info(
            "presence (%s) started: %d phones every %.0f s",
            self._config.mode,
            len(self._config.phones),
            self._config.scan_interval_s,
        )
        failures = 0
        while not stop():
            try:
                self.scan_once()
                failures = 0
            except Exception as exc:  # never take the pipeline down
                failures += 1
                log = logger.error if failures in (1, 10) or failures % 60 == 0 else logger.debug
                log("presence scan failed (%d in a row): %s", failures, exc)
            _sleep_until(stop, self._config.scan_interval_s)


def _sleep_until(stop: Callable[[], bool], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not stop() and time.monotonic() < deadline:
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))


# --- queries -----------------------------------------------------------------------


def presence_at(db: Database, config: PresenceConfig, at: datetime) -> bool | None:
    """Whether any phone was home at ``at``; None when there are no scans around it
    (scanner not running), so callers fall back to the behaviour without presence."""
    grace = timedelta(minutes=config.home_grace_min)
    after = timedelta(seconds=max(2 * config.scan_interval_s, 120))
    scans = db.presence_scans(at - grace, at + after)
    if not scans:
        return None
    return any(seen for _when, seen in scans)


class PresenceIndex:
    """``presence_at`` over a list of scans already loaded (for many clips at once)."""

    def __init__(
        self, scans: Sequence[tuple[datetime, tuple[str, ...]]], config: PresenceConfig
    ) -> None:
        self._times = [when for when, _seen in scans]
        self._seen = [bool(seen) for _when, seen in scans]
        self._grace = timedelta(minutes=config.home_grace_min)
        self._after = timedelta(seconds=max(2 * config.scan_interval_s, 120))

    def at(self, moment: datetime) -> bool | None:
        lo = bisect.bisect_left(self._times, moment - self._grace)
        hi = bisect.bisect_right(self._times, moment + self._after)
        if lo >= hi:
            return None
        return any(self._seen[lo:hi])


@dataclass(frozen=True)
class Stay:
    start: datetime
    end: datetime | None  # None: still home


def stays(
    scans: Sequence[tuple[datetime, tuple[str, ...]]],
    phone: str,
    grace: timedelta,
    now: datetime,
) -> list[Stay]:
    """Periods a phone counted as home (sightings closer than ``grace`` are merged)."""
    out: list[Stay] = []
    start: datetime | None = None
    last: datetime | None = None
    for when, seen in scans:
        if phone not in seen:
            continue
        if start is None or last is None or when - last > grace:
            if start is not None and last is not None:
                out.append(Stay(start, last))
            start = when
        last = when
    if start is not None and last is not None:
        out.append(Stay(start, None if now - last <= grace else last))
    return out
