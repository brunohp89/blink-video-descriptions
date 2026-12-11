"""Gemini prepay balance: estimate and low-balance alerts.

Google exposes the Gemini API prepay balance only in the AI Studio Billing page; there
is no API to read it (checked December 2026). So the user enters the balance shown
there in the web app after each top-up, and the estimate subtracts the spend recorded
since then. The spend comes from our token-based cost estimates, so the result can
drift from Google's figure by a few cents; re-entering the balance resets the drift.

Two alerts, each sent once:

* the estimated balance drops below ``cloud.low_balance_alert_usd`` (once per entered
  balance, so a top-up re-arms it);
* Gemini refuses a request because the credit is used up (HTTP 402), at most once a day.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from blink_describer.config import AppConfig
from blink_describer.notifiers.base import Notification, Notifier, NotifyError
from blink_describer.storage import Database, from_iso, to_iso

logger = logging.getLogger(__name__)

LOW_ALERT_KEY = "low_balance_alert_snapshot"
EXHAUSTED_ALERT_KEY = "credit_exhausted_alert_at"
EXHAUSTED_ALERT_EVERY = timedelta(days=1)

# google-genai errors are recorded as "ClientError 402: ..." by the Gemini describer.
_EXHAUSTED = re.compile(r"\b402\b|prepay\w* credits? (?:are|is) depleted", re.IGNORECASE)


@dataclass(frozen=True)
class BalanceEstimate:
    entered_usd: float
    entered_at: datetime
    spent_since_usd: float

    @property
    def remaining_usd(self) -> float:
        return self.entered_usd - self.spent_since_usd


def estimate_balance(db: Database) -> BalanceEstimate | None:
    snapshot = db.latest_balance()
    if snapshot is None:
        return None
    return BalanceEstimate(
        entered_usd=snapshot.amount_usd,
        entered_at=snapshot.recorded_at,
        spent_since_usd=db.cost_since(snapshot.recorded_at),
    )


def is_credit_exhausted(error: str | None) -> bool:
    return bool(error) and _EXHAUSTED.search(error or "") is not None


class BalanceMonitor:
    def __init__(self, config: AppConfig, db: Database, notifiers: Sequence[Notifier]) -> None:
        self._threshold = config.cloud.low_balance_alert_usd
        self._db = db
        self._notifiers = list(notifiers)
        web = config.web
        self._link = f"{web.base_url.rstrip('/')}/diagnostica" if web is not None else None

    def check(self, errors: Sequence[str], now: datetime) -> None:
        """Call after each description; ``errors`` are the chain's provider errors."""
        if not self._notifiers:
            return
        if any(is_credit_exhausted(e) for e in errors):
            self._credit_exhausted(now)
        self._low_balance()

    def _low_balance(self) -> None:
        snapshot = self._db.latest_balance()
        if snapshot is None or self._db.get_setting(LOW_ALERT_KEY) == str(snapshot.id):
            return
        estimate = estimate_balance(self._db)
        if estimate is None or estimate.remaining_usd >= self._threshold:
            return
        sent = self._send(
            Notification(
                title="Credito Gemini quasi finito",
                message=(
                    f"Saldo stimato ${max(estimate.remaining_usd, 0):.2f}. Ricarica da "
                    "AI Studio e aggiorna il saldo nella scheda Diagnostica."
                ),
                priority=4,
                tags=("money_with_wings",),
                category="system",
                click_url=self._link,
            )
        )
        if sent:
            self._db.set_setting(LOW_ALERT_KEY, str(snapshot.id))
            logger.warning("low Gemini balance alert: $%.2f left", estimate.remaining_usd)

    def _credit_exhausted(self, now: datetime) -> None:
        last = self._db.get_setting(EXHAUSTED_ALERT_KEY)
        if last is not None and now - from_iso(last) < EXHAUSTED_ALERT_EVERY:
            return
        sent = self._send(
            Notification(
                title="Credito Gemini esaurito",
                message=(
                    "Google rifiuta le richieste: le clip sono analizzate solo dal computer "
                    "di casa, se acceso. Ricarica da AI Studio."
                ),
                priority=5,
                tags=("warning",),
                category="system",
                click_url=self._link,
            )
        )
        if sent:
            self._db.set_setting(EXHAUSTED_ALERT_KEY, to_iso(now))
            logger.error("Gemini credit exhausted (HTTP 402): alert sent")

    def _send(self, notification: Notification) -> bool:
        """True when at least one channel delivered it (a later check retries otherwise)."""
        delivered = False
        for notifier in self._notifiers:
            try:
                notifier.send(notification)
                delivered = True
            except NotifyError as exc:
                logger.warning("balance alert via %s failed: %s", notifier.channel, exc)
        return delivered
