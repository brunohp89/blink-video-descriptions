"""Describer chain with escalation to stronger describers.

Describers are tried in order. An unavailable describer (gaming PC off or busy) is
skipped and a failed call moves on to the next one. With ``escalate_when="no_notify"``
(default) a clip whose answer would not trigger a notification is passed on to the
next, stronger describer; with ``"quiet"`` only clips in which nothing at all was seen.
Phase 0a round 3 showed why ``no_notify`` is safer: on the two tampering clips the
cheaper model reported "a person inside" (not quiet, no notification), so with
``quiet`` the chain stopped there and never asked the model that got them right.

Example: ``[lmstudio_pc, gemini_flash_lite_video, gemini_hydrogen_video]`` runs the
local model when the PC is free, otherwise starts from Flash-Lite, and only calls
Hydrogen for clips that the previous models would not notify.

Species check (``escalate_species``, e.g. ``[cat, dog, other]``): when a describer
before the last reports one of these species, the clip goes straight to the last
(strongest) describer, even if it would notify, and the describers in between are
skipped. The cheap model's species often are wrong (the household dog as a cat);
the last describer, given the reference photos, settles it. If the last one is not
available, throttled or fails, the earlier answer stands.

Presence (``someone_home``, from the phones on the home Wi-Fi): with
``stop_when_home``, while someone is home a clip stops at the first cloud describer
(Flash-Lite) when it would not notify and shows only people inside (almost always one
of the family) or nothing at all, saving the stronger model; the free local model
always hands such clips on to the first cloud describer. For empty clips this
applies only outside the evening/night window (``indoor_people_from``-``until``): at
night an empty clip still goes on. With ``notify_indoor_when_away`` people inside
notify when nobody is home, so such a clip stops there too because it notifies.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from blink_describer.config import NotificationPolicyConfig
from blink_describer.describers.base import Describer, DescribeRequest, DescribeResult
from blink_describer.describers.schema import ClipDescription
from blink_describer.rules.policy import decide_for_description, in_time_window

EscalateWhen = Literal["no_notify", "quiet", "never"]

logger = logging.getLogger(__name__)


def is_quiet(description: ClipDescription) -> bool:
    """True when the describer saw nothing worth reporting."""
    return not (
        description.people_count
        or description.people_indoor_visible
        or description.animals
        or description.vehicles
        or description.package
        or description.unusual
    )


@dataclass(frozen=True)
class ChainStep:
    backend: str
    result: DescribeResult | None  # None when the describer was not available
    note: str


@dataclass(frozen=True)
class ChainResult:
    final: DescribeResult | None
    steps: tuple[ChainStep, ...]

    @property
    def cost_usd(self) -> float:
        return sum(step.result.cost_usd for step in self.steps if step.result is not None)

    @property
    def errors(self) -> tuple[str, ...]:
        """Provider and output errors of the describers that ran."""
        return tuple(
            step.result.error
            for step in self.steps
            if step.result is not None and step.result.error
        )

    @property
    def path(self) -> str:
        """Compact trail, e.g. ``lmstudio_pc:quiet > gemini_flash_lite_video:found``."""
        return " > ".join(f"{step.backend}:{step.note}" for step in self.steps)

    def step_records(self) -> list[dict[str, object]]:
        """Every step with what its model said, for the clip page (``chain_steps``)."""
        records: list[dict[str, object]] = []
        for step in self.steps:
            record: dict[str, object] = {"backend": step.backend, "note": step.note}
            result = step.result
            if result is not None:
                description = result.description
                record.update(
                    provider=result.provider,
                    model=result.model,
                    summary=description.summary if description is not None else None,
                    animals=list(description.animals) if description is not None else [],
                    cost_usd=result.cost_usd,
                    latency_ms=result.latency_ms,
                    error=(result.error or "")[:300] or None,
                    final=result is self.final,
                )
            records.append(record)
        return records


class DescriberChain:
    def __init__(
        self,
        describers: Sequence[Describer],
        escalate_when: EscalateWhen = "no_notify",
        policy: NotificationPolicyConfig | None = None,
        stop_when_home: bool = False,
        notify_indoor_when_away: bool = False,
        escalate_species: Sequence[str] = (),
    ) -> None:
        if not describers:
            raise ValueError("a describer chain needs at least one describer")
        self._describers = list(describers)
        self._escalate_when: EscalateWhen = escalate_when
        self._policy = policy or NotificationPolicyConfig()
        self._stop_when_home = stop_when_home
        self._notify_indoor_when_away = notify_indoor_when_away
        self._escalate_species = frozenset(s.lower() for s in escalate_species)

    def needs_keyframes(self, allow_cloud: bool = True) -> bool:
        """Whether any describer that may run takes keyframes (so they must be extracted)."""
        return any(
            d.input_mode == "keyframes" and (allow_cloud or d.local) for d in self._describers
        )

    def nobody_home(self, someone_home: bool | None) -> bool:
        """Whether the 'people inside when nobody is home' rule applies."""
        return self._notify_indoor_when_away and someone_home is False

    def _escalate(
        self, description: ClipDescription, request: DescribeRequest, someone_home: bool | None
    ) -> str | None:
        """Why the clip goes to the next describer, None to stop here, or ``"home"`` to
        stop because someone is home and the clip is empty or shows only people inside."""
        when = request.context.recorded_at_local
        quiet = is_quiet(description)
        if quiet and self._daytime_at_home(someone_home, when):
            return "home"
        if self._escalate_when == "quiet" and quiet:
            return "quiet"
        if self._escalate_when == "no_notify":
            decision = decide_for_description(
                self._policy, description, when, nobody_home=self.nobody_home(someone_home)
            )
            if not decision.notify:
                if (
                    self._stop_when_home
                    and someone_home is True
                    and description.people_indoor_visible > 0
                ):
                    return "home"
                return "quiet" if quiet else "no-notify"
        return None

    def _daytime_at_home(self, someone_home: bool | None, when: datetime | None) -> bool:
        """Someone is home and the clip is outside the evening/night window."""
        if not self._stop_when_home or someone_home is not True or when is None:
            return False
        policy = self._policy
        return not in_time_window(
            when.time(), policy.indoor_people_from, policy.indoor_people_until
        )

    def describe(
        self,
        request: DescribeRequest,
        allow_cloud: bool = True,
        someone_home: bool | None = None,
    ) -> ChainResult:
        """Run the chain. ``allow_cloud=False`` (throttled clip) skips paid describers;
        ``someone_home`` is the presence at recording time (None: unknown or not used)."""
        steps: list[ChainStep] = []
        final: DescribeResult | None = None
        last = len(self._describers) - 1
        index = -1
        while index < last:
            index += 1
            describer = self._describers[index]
            if not allow_cloud and not describer.local:
                steps.append(ChainStep(describer.name, None, "throttled"))
                continue
            if not describer.is_available():
                steps.append(ChainStep(describer.name, None, "unavailable"))
                continue
            if describer.input_mode == "keyframes" and not request.keyframes:
                steps.append(ChainStep(describer.name, None, "no keyframes"))
                continue
            result = describer.describe(request)
            if result.description is None:
                steps.append(ChainStep(describer.name, result, "failed"))
                continue
            final = result
            species = self._escalate_species & {a.lower() for a in result.description.animals}
            if species and index < last:
                steps.append(ChainStep(describer.name, result, "species"))
                for skipped in self._describers[index + 1 : last]:
                    steps.append(ChainStep(skipped.name, None, "skipped"))
                index = last - 1
                continue
            reason = self._escalate(result.description, request, someone_home)
            if reason == "home" and describer.local:
                # The free local model never stops the chain: the first cloud describer
                # still checks; the presence stop only saves the stronger, paid ones.
                reason = "quiet" if is_quiet(result.description) else "no-notify"
            if reason == "home":
                steps.append(ChainStep(describer.name, result, "home"))
                break
            if reason is not None:
                steps.append(ChainStep(describer.name, result, reason))
                continue
            steps.append(ChainStep(describer.name, result, "found"))
            break
        chain = ChainResult(final=final, steps=tuple(steps))
        logger.info("chain: %s", chain.path)
        return chain
