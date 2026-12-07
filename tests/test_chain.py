from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from blink_describer.config import load_config
from blink_describer.describers.base import DescribeRequest, DescribeResult, InputMode
from blink_describer.describers.chain import DescriberChain
from blink_describer.describers.prompt import ClipContext
from blink_describer.describers.schema import parse_description
from blink_describer.media import Keyframe
from tests.conftest import VALID_JSON

QUIET = (
    '{"summary": "Nessuna attività rilevante.", "people_count": 0, "people_indoor_visible": 0, '
    '"vehicles": [], "animals": [], "package": false, "activity": "none", "unusual": false, '
    '"confidence": 0.9}'
)
REQUEST = DescribeRequest(
    clip_path=Path("clip.mp4"),
    context=ClipContext("Deck", None, None, 10),
    keyframes=[Keyframe(1.0, b"\xff\xd8")],
)


@dataclass
class FakeDescriber:
    name: str
    output: str | None  # None = invalid answer
    available: bool = True
    cost: float = 0.0
    provider: str = "fake"
    model: str = "fake"
    input_mode: InputMode = "keyframes"
    calls: list[int] = field(default_factory=list)

    def is_available(self) -> bool:
        return self.available

    def describe(self, request: DescribeRequest) -> DescribeResult:
        self.calls.append(1)
        return DescribeResult(
            backend=self.name,
            provider=self.provider,
            model=self.model,
            input_mode=self.input_mode,
            description=parse_description(self.output) if self.output else None,
            raw_text=self.output,
            error=None if self.output else "invalid",
            attempts=1,
            latency_ms=1,
            cost_usd=self.cost,
        )


def test_stops_at_first_finding() -> None:
    local, lite, hydro = (
        FakeDescriber("local", VALID_JSON),
        FakeDescriber("lite", QUIET),
        FakeDescriber("hydro", QUIET),
    )
    result = DescriberChain([local, lite, hydro]).describe(REQUEST)
    assert result.final is not None and result.final.backend == "local"
    assert not lite.calls and not hydro.calls
    assert result.path == "local:found"


def test_pc_off_and_quiet_escalation() -> None:
    local = FakeDescriber("local", VALID_JSON, available=False)
    lite = FakeDescriber("lite", QUIET, cost=0.0004)
    hydro = FakeDescriber("hydro", VALID_JSON, cost=0.006)
    result = DescriberChain([local, lite, hydro]).describe(REQUEST)
    assert result.final is not None and result.final.backend == "hydro"
    assert result.path == "local:unavailable > lite:quiet > hydro:found"
    assert result.cost_usd == pytest.approx(0.0064)


def test_all_quiet_keeps_last_answer_and_failures_move_on() -> None:
    chain = DescriberChain(
        [FakeDescriber("local", None), FakeDescriber("lite", QUIET), FakeDescriber("hy", QUIET)]
    )
    result = chain.describe(REQUEST)
    assert result.final is not None and result.final.backend == "hy"
    assert result.path == "local:failed > lite:quiet > hy:quiet"


def test_no_escalation_when_disabled() -> None:
    lite, hydro = FakeDescriber("lite", QUIET), FakeDescriber("hydro", VALID_JSON)
    result = DescriberChain([lite, hydro], escalate_when_quiet=False).describe(REQUEST)
    assert result.final is not None and result.final.backend == "lite"
    assert not hydro.calls


def test_example_config_chain() -> None:
    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    assert config.pipeline is not None
    assert config.pipeline.chain == [
        "lmstudio_pc",
        "gemini_flash_lite_video",
        "gemini_hydrogen_video",
    ]
