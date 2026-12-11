"""Daily digest: one evening push with the day in numbers. No model is called (free).

Example: "23 clip, 5 notificate. Persone fuori in 4, pacchi 1, veicoli 2. Animali:
3 scoiattoli, 1 volpe. Spesa AI $0.09." Sent once a day at ``digest.time`` (local) by
the worker; the tap opens that day's timeline.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, time, timedelta

from blink_describer.config import AppConfig
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import Database

logger = logging.getLogger(__name__)

SETTING = "digest_last_day"

# Italian (singular, plural) for the species in the description schema.
SPECIES_IT = {
    "dog": ("cane", "cani"), "cat": ("gatto", "gatti"), "deer": ("cervo", "cervi"),
    "squirrel": ("scoiattolo", "scoiattoli"), "chipmunk": ("tamia", "tamia"),
    "rabbit": ("coniglio", "conigli"), "raccoon": ("procione", "procioni"),
    "opossum": ("opossum", "opossum"), "skunk": ("puzzola", "puzzole"),
    "fox": ("volpe", "volpi"), "coyote": ("coyote", "coyote"),
    "groundhog": ("marmotta", "marmotte"), "bird": ("uccello", "uccelli"),
    "other": ("altro animale", "altri animali"),
}  # fmt: skip


def _species(name: str, count: int) -> str:
    one, many = SPECIES_IT.get(name, (name, name))
    return f"{count} {one if count == 1 else many}"


def digest_message(db: Database, start: datetime, end: datetime) -> str:
    """The day's numbers in one or two short sentences (Italian)."""
    views = db.clip_views(start, end, limit=100_000)
    if not views:
        return "Giornata tranquilla: nessuna clip registrata."
    described = [v for v in views if v.description]
    not_analysed = len(views) - len(described)
    notified = sum(v.notified for v in views)

    def count(key: str) -> int:
        return sum(1 for v in described if (v.description or {}).get(key))

    animals: Counter[str] = Counter()
    for view in described:
        for animal in set((view.description or {}).get("animals") or []):
            animals[str(animal)] += 1

    parts = [f"{len(views)} clip, {notified} notificate."]
    facts = [
        f"persone fuori in {n}" if (n := count("people_count")) else "",
        f"pacchi {n}" if (n := count("package")) else "",
        f"veicoli {n}" if (n := count("vehicles")) else "",
        f"comportamenti sospetti {n}" if (n := count("unusual")) else "",
    ]
    facts = [f for f in facts if f]
    if facts:
        parts.append(facts[0][0].upper() + ", ".join(facts)[1:] + ".")
    if animals:
        parts.append(
            "Animali: " + ", ".join(_species(a, n) for a, n in animals.most_common()) + "."
        )
    if not_analysed:
        parts.append(f"Non analizzate: {not_analysed}.")
    parts.append(f"Spesa AI ${db.cost_since(start) - db.cost_since(end):.2f}.")
    return " ".join(parts)


def status_line(db: Database, day: str) -> str:
    """Last line of the digest: everything fine, or what needs a look."""
    from blink_describer.health import current_problems

    issues = list(current_problems(db).values())
    outages = int(db.get_setting(f"outages:{day}") or 0)
    if outages:
        issues.insert(0, f"{outages} interruzion{'e' if outages == 1 else 'i'} (ripristinate)")
    line = "✅ Sistema OK." if not issues else "⚠️ Da controllare: " + "; ".join(issues)
    return line + _pi_temperature(db)


def _pi_temperature(db: Database) -> str:
    """ " Raspberry Pi 48-63 °C." from the health monitor's last snapshot (24 h range)."""
    try:
        data = json.loads(db.get_setting("pi_status") or "{}")
        low, high = float(data["temp_min_24h"]), float(data["temp_max_24h"])
    except (ValueError, KeyError, TypeError):
        return ""
    return f" Raspberry Pi {low:.0f}-{high:.0f} °C."


class DigestSender:
    def __init__(
        self,
        config: AppConfig,
        db: Database,
        notifiers: Sequence[Notifier],
        now: Callable[[], datetime],
    ) -> None:
        self._config = config
        self._db = db
        self._notifiers = list(notifiers)
        self._now = now

    def check(self) -> bool:
        """Send today's digest if it is time and it was not sent yet. True when sent."""
        digest = self._config.digest
        if not digest.enabled or not self._notifiers:
            return False
        local = self._now().astimezone(self._config.tz)
        if local.time() < digest.at or self._db.get_setting(SETTING) == local.date().isoformat():
            return False
        start = datetime.combine(local.date(), time.min, self._config.tz)
        end = start + timedelta(days=1)
        web = self._config.web
        clips = digest_message(self._db, start, min(end, self._now()))
        notification = Notification(
            title=f"Riepilogo di oggi ({local:%d/%m})",
            message=clips + " " + status_line(self._db, local.date().isoformat()),
            priority=2,
            tags=("clipboard",),
            tag="digest",
            category="digest",
            click_url=f"{web.base_url.rstrip('/')}/?day={local.date().isoformat()}"
            if web
            else None,
        )
        # Phones without system alerts get the clips only, without the system line.
        clips_only = replace(notification, message=clips, category="digest-clips")
        delivered = False
        for notifier in self._notifiers:
            for version in (notification, clips_only):
                try:
                    notifier.send(version)
                    delivered = True
                except NotifyError as exc:
                    logger.warning("digest via %s failed: %s", notifier.channel, exc)
        if delivered:
            self._db.set_setting(SETTING, local.date().isoformat())
            logger.info("daily digest sent: %s", notification.message)
        return delivered
