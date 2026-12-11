"""Who got into the Pi, and from where: SSH, TeamViewer and the web app.

Read every 5 minutes by the access monitor (in the describer service, as root):

* SSH: sshd's messages in the journal (logins, wrong passwords, unknown user names);
* TeamViewer: its log of incoming sessions (remote ID, name, start and end);
* web app: the logins it records in ``web_logins``, with the address, country and
  Cloudflare Access account that Cloudflare passes on;
* now: the TCP ports open to the network and who is connected to them (``ss``).

The snapshot goes in the ``access_status`` setting, for the "Accessi" panel of
Diagnostica. One push (category ``security``) per event worth a look:

* an SSH login from an address never seen before;
* ``ssh_fail_alert`` failed SSH logins from one address within 24 hours;
* a TeamViewer session from a remote ID never seen before;
* a web login from a country or a Cloudflare account never seen before;
* ``web_fail_alert`` wrong web passwords within 24 hours: whoever typed them got past
  Cloudflare Access.

On the first run whatever is already in the logs is taken as known, without a push:
the panel lists it, to be checked once by eye.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

from blink_describer.config import AppConfig
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import Database, from_iso, to_iso

logger = logging.getLogger(__name__)

STATUS_KEY = "access_status"
SEEN_KEY = "access_seen"
CHECK_EVERY = timedelta(minutes=5)
WINDOW = timedelta(days=7)  # what the panel shows
BURST = timedelta(hours=24)  # failed logins are counted over this
TEAMVIEWER_LOGS = "/var/log/teamviewer*/Connections_incoming.txt"
MAX_LOGINS = 25

PORT_LABELS = {
    22: "SSH",
    111: "rpcbind",
    5938: "TeamViewer",
    8080: "app web",
}

_ACCEPTED = re.compile(r"^Accepted (\S+) for (\S+) from (\S+) port \d+")
_FAILED = re.compile(r"^Failed (\S+) for (invalid user )?(\S*) from (\S+) port \d+")
_INVALID = re.compile(r"^Invalid user (\S*) from (\S+) port \d+")
_HOME_NETWORKS = [
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "fc00::/7",
        "fe80::/10",
    )
]
_PROCESS = re.compile(r'\(\("([^"]+)"')


@dataclass
class AccessEvent:
    at: datetime
    via: str  # "ssh", "teamviewer" or "web"
    ok: bool
    who: str  # account used (SSH, web) or remote name (TeamViewer)
    origin: str  # IP address, or the remote TeamViewer ID
    detail: str = ""  # how: password, publickey, RemoteControl, Cloudflare account...
    country: str = ""  # web only: Cloudflare's two-letter country code


# --- parsers (pure) -----------------------------------------------------------------


def network(address: str) -> str:
    """Where an address is, in words: home network, VPN mesh or internet."""
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return ""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return "questo Pi"
    if ip in ipaddress.ip_network("100.64.0.0/10"):
        return "Meshnet/VPN"
    if any(ip in net for net in _HOME_NETWORKS):
        return "rete di casa"
    return "Internet"


def parse_ssh(entries: Iterable[tuple[datetime, str]]) -> list[AccessEvent]:
    """sshd messages -> logins and failures. One failure per attempt: an unknown user
    counts once, from its "Invalid user" line, not again on its "Failed" line."""
    events: list[AccessEvent] = []
    for at, message in entries:
        if m := _ACCEPTED.match(message):
            events.append(AccessEvent(at, "ssh", True, m[2], m[3], m[1]))
        elif m := _INVALID.match(message):
            events.append(AccessEvent(at, "ssh", False, m[1], m[2], "utente inesistente"))
        elif (m := _FAILED.match(message)) and not m[2]:
            events.append(AccessEvent(at, "ssh", False, m[3], m[4], m[1]))
    return events


def parse_journal_json(text: str) -> list[tuple[datetime, str]]:
    entries = []
    for line in text.splitlines():
        try:
            data = json.loads(line)
            at = datetime.fromtimestamp(int(data["__REALTIME_TIMESTAMP"]) / 1e6, UTC)
            message = data.get("MESSAGE")
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(message, str):
            entries.append((at, message))
    return entries


def parse_teamviewer(text: str, tz: tzinfo) -> list[AccessEvent]:
    """TeamViewer's Connections_incoming.txt: tab-separated remote ID, remote name,
    start, end (dd-mm-yyyy HH:MM:SS in UTC, whatever the Pi's time zone), local
    account, session type. ``tz`` is only for the end time shown in the panel."""
    events = []
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) < 6 or not fields[0].strip().isdigit():
            continue
        try:
            start = datetime.strptime(fields[2], "%d-%m-%Y %H:%M:%S").replace(tzinfo=UTC)
        except ValueError:
            continue
        try:
            end = datetime.strptime(fields[3], "%d-%m-%Y %H:%M:%S").replace(tzinfo=UTC)
            until = f"fino alle {end.astimezone(tz):%H:%M}"
        except ValueError:
            until = "in corso"
        detail = f"{fields[5].strip() or 'sessione'}, {until}"
        events.append(AccessEvent(start, "teamviewer", True, fields[1], fields[0], detail))
    return events


def _split_address(text: str) -> tuple[str, int] | None:
    host, _, port = text.rpartition(":")
    if not port.isdigit():
        return None
    return host.split("%")[0].strip("[]"), int(port)


def parse_listening(text: str) -> list[dict[str, object]]:
    """``ss -ltnpH`` -> TCP ports open to the network (loopback-only ones left out)."""
    ports: dict[int, dict[str, object]] = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        local = _split_address(fields[3])
        if local is None or network(local[0]) == "questo Pi":
            continue
        host, port = local
        process = _PROCESS.search(line)
        name = process[1] if process else ""
        entry = ports.setdefault(
            port, {"port": port, "label": PORT_LABELS.get(port, name or "?"), "everywhere": False}
        )
        if host in ("0.0.0.0", "::", "*"):
            entry["everywhere"] = True
        elif not entry["everywhere"]:
            entry["only"] = network(host)
    return sorted(ports.values(), key=lambda p: int(str(p["port"])))


def parse_connected(text: str, ports: Iterable[int]) -> list[dict[str, object]]:
    """``ss -tnH state established`` -> who is connected from outside to an open port
    (one entry per service and address, however many connections it has)."""
    open_ports = set(ports)
    found: list[dict[str, object]] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        local, peer = _split_address(fields[2]), _split_address(fields[3])
        if local is None or peer is None or local[1] not in open_ports:
            continue
        if network(peer[0]) == "questo Pi":
            continue
        label = PORT_LABELS.get(local[1], str(local[1]))
        entry: dict[str, object] = {"label": label, "peer": peer[0], "network": network(peer[0])}
        if entry not in found:
            found.append(entry)
    return found


# --- readers (system) ---------------------------------------------------------------


def _run(cmd: list[str]) -> str | None:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


@dataclass
class SystemView:
    ssh: list[AccessEvent] | None  # None: the journal could not be read
    teamviewer: list[AccessEvent] | None  # None: TeamViewer not installed
    listening: list[dict[str, object]]
    connected: list[dict[str, object]]


def read_system(since: datetime, tz: tzinfo) -> SystemView:
    journal = _run(
        [
            "journalctl", "-u", "ssh", "-u", "sshd", "-o", "json", "--no-pager",
            "-n", "20000", "--since", since.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
        ]
    )  # fmt: skip
    ssh = parse_ssh(parse_journal_json(journal)) if journal is not None else None
    teamviewer: list[AccessEvent] | None = None
    for path in sorted(Path("/").glob(TEAMVIEWER_LOGS.lstrip("/"))):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        teamviewer = (teamviewer or []) + parse_teamviewer(text, tz)
    listening = parse_listening(_run(["ss", "-ltnpH"]) or "")
    ports = [int(str(p["port"])) for p in listening]
    connected = parse_connected(_run(["ss", "-tnH", "state", "established"]) or "", ports)
    return SystemView(ssh, teamviewer, listening, connected)


SystemReader = Callable[[datetime, tzinfo], SystemView]


# --- monitor ------------------------------------------------------------------------


class AccessMonitor:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        notifiers: Sequence[Notifier],
        now: Callable[[], datetime],
        reader: SystemReader | None = None,  # None: off (tests); the service passes read_system
    ) -> None:
        self._config = config
        self._db = db
        self._notifiers = list(notifiers)
        self._now = now
        self._reader = reader
        self._last_check: datetime | None = None

    def check(self) -> None:
        if self._reader is None or not self._config.health.access_checks:
            return
        now = self._now()
        if self._last_check is not None and now - self._last_check < CHECK_EVERY:
            return
        self._last_check = now
        view = self._reader(now - WINDOW, self._config.tz)
        web = [
            AccessEvent(w.at, "web", w.ok, w.email or "", w.ip, w.email or "", w.country or "")
            for w in self._db.web_logins(now - WINDOW)
        ]
        found = [*(view.ssh or []), *(view.teamviewer or []), *web]
        # TeamViewer's log holds its whole history: keep the same 7 days as the others.
        events = sorted((e for e in found if e.at >= now - WINDOW), key=lambda e: e.at)
        seen = self._load_seen()
        first_run = not seen.get("ready")
        alerts = self._new_origins(events, seen, now, first_run)
        alerts += self._bursts(events, seen, now, first_run)
        seen["ready"] = True
        self._db.set_setting(SEEN_KEY, json.dumps(seen))
        self._store(view, events, seen, now)
        for notification in alerts:
            self._send(notification)

    # --- detection -------------------------------------------------------------------

    def _load_seen(self) -> dict[str, object]:
        try:
            data = json.loads(self._db.get_setting(SEEN_KEY) or "{}")
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def _new_origins(
        self, events: list[AccessEvent], seen: dict[str, object], now: datetime, first: bool
    ) -> list[Notification]:
        """Successful logins from somewhere never seen before."""
        known = _section(seen, "known")  # "ssh:1.2.3.4" -> first seen (iso or "baseline")
        alerts = []
        for event in events:
            if not event.ok:
                continue
            keys = []
            if event.via in ("ssh", "teamviewer"):
                keys.append(f"{event.via}:{event.origin}")
            elif event.via == "web":
                if event.country:
                    keys.append(f"web-country:{event.country}")
                if event.who:
                    keys.append(f"web-account:{event.who}")
            for key in keys:
                if key in known:
                    continue
                known[key] = "baseline" if first else to_iso(event.at)
                if not first:
                    alerts.append(self._new_login_alert(event, key))
        return alerts

    def _bursts(
        self, events: list[AccessEvent], seen: dict[str, object], now: datetime, first: bool
    ) -> list[Notification]:
        """Many failures in 24 h: per address for SSH, in total for the web password."""
        health = self._config.health
        alerted = _section(seen, "alerted")  # key -> iso of the last push
        for key in [k for k, v in alerted.items() if now - from_iso(str(v)) > BURST]:
            del alerted[key]
        recent = [e for e in events if not e.ok and now - e.at <= BURST]
        alerts = []
        per_ip = Counter(e.origin for e in recent if e.via == "ssh")
        for ip, count in per_ip.items():
            key = f"ssh-fail:{ip}"
            if count >= health.ssh_fail_alert and key not in alerted:
                alerted[key] = to_iso(now)
                if not first:
                    where = network(ip)
                    alerts.append(
                        Notification(
                            "Tentativi di accesso SSH",
                            f"{count} accessi SSH falliti in 24 ore da {ip}"
                            f"{f' ({where})' if where else ''}. Se non sei tu, qualcuno sta "
                            "provando password sul Pi: vedi Diagnostica > Accessi.",
                            priority=4,
                            tags=("warning",),
                            click_url="/diagnostica#accessi",
                            tag=key,
                            category="security",
                        )
                    )
        web_fails = [e for e in recent if e.via == "web"]
        if len(web_fails) >= health.web_fail_alert and "web-fail" not in alerted:
            alerted["web-fail"] = to_iso(now)
            if not first:
                last = web_fails[-1]
                alerts.append(
                    Notification(
                        "Password dell'app sbagliata",
                        f"{len(web_fails)} password sbagliate in 24 ore, l'ultima da "
                        f"{last.origin}{f' ({last.country})' if last.country else ''}"
                        f"{f', account Cloudflare {last.who}' if last.who else ''}. "
                        "Se non sei tu, qualcuno ha superato Cloudflare Access.",
                        priority=4,
                        tags=("warning",),
                        click_url="/diagnostica#accessi",
                        tag="web-fail",
                        category="security",
                    )
                )
        return alerts

    def _new_login_alert(self, event: AccessEvent, key: str) -> Notification:
        when = event.at.astimezone(self._config.tz).strftime("%d/%m %H:%M")
        if event.via == "ssh":
            where = network(event.origin)
            title = "Nuovo accesso SSH"
            text = (
                f"{when}: {event.who} è entrato con {event.detail} da {event.origin}"
                f"{f' ({where})' if where else ''}, un indirizzo mai visto prima."
            )
        elif event.via == "teamviewer":
            title = "Nuovo accesso TeamViewer"
            text = (
                f"{when}: sessione da un ID mai visto prima, {event.origin} "
                f"({event.who or 'senza nome'})."
            )
        else:
            title = "Nuovo accesso all'app"
            novelty = (
                f"dal paese {event.country}" if key.startswith("web-country") else
                f"con l'account Cloudflare {event.who}"
            )  # fmt: skip
            text = f"{when}: login {novelty}, mai visto prima. Indirizzo {event.origin}."
        return Notification(
            title,
            text + " Se non sei tu, vedi Diagnostica > Accessi.",
            priority=4,
            tags=("warning",),
            click_url="/diagnostica#accessi",
            tag=key,
            category="security",
        )

    # --- snapshot --------------------------------------------------------------------

    def _store(
        self, view: SystemView, events: list[AccessEvent], seen: dict[str, object], now: datetime
    ) -> None:
        known = _section(seen, "known")

        def new(event: AccessEvent) -> bool:
            keys = [f"{event.via}:{event.origin}"]
            if event.via == "web":
                keys = [f"web-country:{event.country}", f"web-account:{event.who}"]
            for key in keys:
                first = known.get(key)
                if first and first != "baseline" and now - from_iso(str(first)) <= WINDOW:
                    return True
            return False

        logins = [
            {**_event_dict(e), "network": network(e.origin), "new": new(e)}
            for e in reversed(events)
            if e.ok
        ][:MAX_LOGINS]
        week = [e for e in events if not e.ok]
        day = [e for e in week if now - e.at <= BURST]
        top = Counter((e.via, e.origin) for e in week).most_common(5)
        data = {
            "at": to_iso(now),
            "logins": logins,
            "failures": {
                "ssh_24h": sum(e.via == "ssh" for e in day),
                "ssh_7d": sum(e.via == "ssh" for e in week),
                "web_24h": sum(e.via == "web" for e in day),
                "web_7d": sum(e.via == "web" for e in week),
                "top": [
                    {"via": via, "origin": origin, "count": n, "network": network(origin)}
                    for (via, origin), n in top
                ],
            },
            "listening": view.listening,
            "connected": view.connected,
            "ssh_read": view.ssh is not None,
            "teamviewer": view.teamviewer is not None,
        }
        self._db.set_setting(STATUS_KEY, json.dumps(data))

    def _send(self, notification: Notification) -> None:
        for notifier in self._notifiers:
            try:
                notifier.send(notification)
            except NotifyError as exc:
                logger.warning("access alert via %s failed: %s", notifier.channel, exc)
        logger.warning("%s: %s", notification.title, notification.message)


def _section(seen: dict[str, object], name: str) -> dict[str, object]:
    value = seen.get(name)
    if not isinstance(value, dict):
        value = {}
        seen[name] = value
    return value


def _event_dict(event: AccessEvent) -> dict[str, object]:
    data = asdict(event)
    data["at"] = to_iso(event.at)
    return data
