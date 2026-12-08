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
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from blink_describer.config import NotificationPolicyConfig
from blink_describer.describers.base import Describer, DescribeRequest, DescribeResult
from blink_describer.describers.schema import ClipDescription
from blink_describer.rules.policy import decide_for_description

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


class DescriberChain:
    def __init__(
        self,
        describers: Sequence[Describer],
        escalate_when: EscalateWhen = "no_notify",
        policy: NotificationPolicyConfig | None = None,
    ) -> None:
        if not describers:
            raise ValueError("a describer chain needs at least one describer")
        self._describers = list(describers)
        self._escalate_when: EscalateWhen = escalate_when
        self._policy = policy or NotificationPolicyConfig()

    def needs_keyframes(self, allow_cloud: bool = True) -> bool:
        """Whether any describer that may run takes keyframes (so they must be extracted)."""
        return any(
            d.input_mode == "keyframes" and (allow_cloud or d.local) for d in self._describers
        )

    def _escalate(self, description: ClipDescription, request: DescribeRequest) -> str | None:
        """Why the clip goes to the next describer, or None to stop here."""
        if self._escalate_when == "quiet" and is_quiet(description):
            return "quiet"
        if self._escalate_when == "no_notify":
            when = request.context.recorded_at_local
            if not decide_for_description(self._policy, description, when).notify:
                return "quiet" if is_quiet(description) else "no-notify"
        return None

    def describe(self, request: DescribeRequest, allow_cloud: bool = True) -> ChainResult:
        """Run the chain. ``allow_cloud=False`` (throttled clip) skips paid describers."""
        steps: list[ChainStep] = []
        final: DescribeResult | None = None
        for describer in self._describers:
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
            reason = self._escalate(result.description, request)
            if reason is not None:
                steps.append(ChainStep(describer.name, result, reason))
                continue
            steps.append(ChainStep(describer.name, result, "found"))
            break
        chain = ChainResult(final=final, steps=tuple(steps))
        logger.info("chain: %s", chain.path)
        return chain
