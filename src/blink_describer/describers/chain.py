"""Describer chain with escalation on quiet clips.

Describers are tried in order. An unavailable describer (gaming PC off or busy) is
skipped, a failed call moves on to the next one, and, with ``escalate_when_quiet``, a
clip in which a describer sees nothing is passed on to the next, stronger describer.
Phase 0a showed that the cheaper models' errors are almost all missed small animals,
which this catches at a fraction of the strongest model's cost.

Example: ``[lmstudio_pc, gemini_flash_lite_video, gemini_hydrogen_video]`` runs the
local model when the PC is free, otherwise starts from Flash-Lite, and only calls
Hydrogen for clips where the previous model saw nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from blink_describer.describers.base import Describer, DescribeRequest, DescribeResult
from blink_describer.describers.schema import ClipDescription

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
    def path(self) -> str:
        """Compact trail, e.g. ``lmstudio_pc:quiet > gemini_flash_lite_video:found``."""
        return " > ".join(f"{step.backend}:{step.note}" for step in self.steps)


class DescriberChain:
    def __init__(self, describers: Sequence[Describer], escalate_when_quiet: bool = True) -> None:
        if not describers:
            raise ValueError("a describer chain needs at least one describer")
        self._describers = list(describers)
        self._escalate_when_quiet = escalate_when_quiet

    def describe(self, request: DescribeRequest) -> ChainResult:
        steps: list[ChainStep] = []
        final: DescribeResult | None = None
        for describer in self._describers:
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
            if self._escalate_when_quiet and is_quiet(result.description):
                steps.append(ChainStep(describer.name, result, "quiet"))
                continue
            steps.append(ChainStep(describer.name, result, "found"))
            break
        chain = ChainResult(final=final, steps=tuple(steps))
        logger.info("chain: %s", chain.path)
        return chain
