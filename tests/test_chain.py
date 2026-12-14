from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from blink_describer.config import load_config
from blink_describer.describers.base import DescribeRequest, DescribeResult, InputMode, Usage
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
    local: bool = False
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
    result = DescriberChain([lite, hydro], escalate_when="never").describe(REQUEST)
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
    assert config.pipeline.escalate_when == "no_notify"
    assert config.household


INSIDE_ONLY = (
    '{"summary": "Una persona è dentro casa dietro la porta a vetri.", "people_count": 0, '
    '"people_indoor_visible": 1, "vehicles": [], "animals": [], "package": false, '
    '"activity": "none", "unusual": false, "confidence": 0.8}'
)
TAMPERING = (
    '{"summary": "Una donna si sporge dalla porta e stacca una presa.", "people_count": 1, '
    '"people_indoor_visible": 0, "vehicles": [], "animals": [], "package": false, '
    '"activity": "other", "unusual": true, "confidence": 0.9}'
)


def _request_at(hour: int) -> DescribeRequest:
    when = datetime(2026, 12, 4, hour, 0, tzinfo=ZoneInfo("America/New_York"))
    return DescribeRequest(
        clip_path=Path("clip.mp4"),
        context=ClipContext("Deck", None, when, 10),
        keyframes=[Keyframe(1.0, b"\xff\xd8")],
    )


def test_no_notify_escalates_answers_that_would_not_notify() -> None:
    lite, hydro = FakeDescriber("lite", INSIDE_ONLY), FakeDescriber("hydro", TAMPERING)
    result = DescriberChain([lite, hydro], escalate_when="no_notify").describe(_request_at(11))
    assert result.final is not None and result.final.backend == "hydro"
    assert result.path == "lite:no-notify > hydro:found"


def test_quiet_mode_stops_on_person_inside() -> None:
    lite, hydro = FakeDescriber("lite", INSIDE_ONLY), FakeDescriber("hydro", TAMPERING)
    result = DescriberChain([lite, hydro], escalate_when="quiet").describe(_request_at(11))
    assert result.final is not None and result.final.backend == "lite"
    assert not hydro.calls


def test_person_inside_at_night_notifies_and_stops() -> None:
    lite, hydro = FakeDescriber("lite", INSIDE_ONLY), FakeDescriber("hydro", TAMPERING)
    result = DescriberChain([lite, hydro]).describe(_request_at(21))
    assert result.final is not None and result.final.backend == "lite"
    assert not hydro.calls


def test_legacy_escalate_flag_is_accepted() -> None:
    from blink_describer.config import PipelineConfig

    assert (
        PipelineConfig.model_validate({"chain": ["a"], "escalate_when_quiet": True}).escalate_when
        == "quiet"
    )
    assert (
        PipelineConfig.model_validate({"chain": ["a"], "escalate_when_quiet": False}).escalate_when
        == "never"
    )


def test_use_household_false_strips_the_notes() -> None:
    from dataclasses import replace

    from blink_describer.describers.base import BaseDescriber, RawResponse

    seen: list[str | None] = []

    class Recorder(BaseDescriber):
        provider = "fake"

        def is_available(self) -> bool:
            return True

        def _call(self, request: DescribeRequest) -> RawResponse:
            seen.append(request.context.household)
            return RawResponse(text=VALID_JSON, usage=Usage())

    request = replace(REQUEST, context=replace(REQUEST.context, household="A dachshund."))
    Recorder("with", "m", "keyframes").describe(request)
    Recorder("without", "m", "keyframes", use_household=False).describe(request)
    assert seen == ["A dachshund.", None]


def _animal(species: str, summary: str = "Un animale attraversa la terrazza.") -> str:
    return (
        f'{{"summary": "{summary}", "people_count": 0, "people_indoor_visible": 0, '
        f'"vehicles": [], "animals": ["{species}"], "package": false, "activity": "passing", '
        '"unusual": false, "confidence": 0.8}'
    )


def test_confusable_species_jump_to_the_last_describer() -> None:
    local = FakeDescriber("local", _animal("cat"), local=True)
    lite = FakeDescriber("lite", _animal("cat"))
    strong = FakeDescriber("strong", _animal("dog", "Oliver attraversa la terrazza."))
    chain = DescriberChain([local, lite, strong], escalate_species=["Cat", "dog", "other"])
    result = chain.describe(REQUEST)
    assert result.final is not None and result.final.backend == "strong"
    assert result.path == "local:species > lite:skipped > strong:found"
    assert lite.calls == []  # straight to the strongest describer
    # What each step said, for the clip page.
    records = result.step_records()
    assert [(r["backend"], r["note"], r.get("final")) for r in records] == [
        ("local", "species", False),
        ("lite", "skipped", None),
        ("strong", "found", True),
    ]
    assert (
        records[0]["animals"] == ["cat"]
        and records[2]["summary"] == "Oliver attraversa la terrazza."
    )
    assert "summary" not in records[1]  # never ran

    # A species not in the list stops as before (an animal notifies).
    lite = FakeDescriber("lite", _animal("squirrel"))
    strong = FakeDescriber("strong", _animal("dog"))
    result = DescriberChain([lite, strong], escalate_species=["cat"]).describe(REQUEST)
    assert result.path == "lite:found" and strong.calls == []

    # Off by default.
    lite = FakeDescriber("lite", _animal("cat"))
    result = DescriberChain([lite, FakeDescriber("strong", _animal("dog"))]).describe(REQUEST)
    assert result.path == "lite:found"


def test_species_check_keeps_the_earlier_answer_when_the_last_cannot_run() -> None:
    lite = FakeDescriber("lite", _animal("cat"))
    strong = FakeDescriber("strong", _animal("dog"), available=False)
    result = DescriberChain([lite, strong], escalate_species=["cat"]).describe(REQUEST)
    assert result.final is not None and result.final.backend == "lite"
    assert result.path == "lite:species > strong:unavailable"

    strong = FakeDescriber("strong", None)  # invalid answer
    result = DescriberChain([lite, strong], escalate_species=["cat"]).describe(REQUEST)
    assert result.final is not None and result.final.backend == "lite"

    strong = FakeDescriber("strong", _animal("dog"))
    result = DescriberChain([lite, strong], escalate_species=["cat"]).describe(
        REQUEST, allow_cloud=False
    )  # throttled clip: no paid describer at all
    assert result.final is None and "strong:throttled" in result.path

    # The last describer itself never re-escalates.
    only = FakeDescriber("only", _animal("cat"))
    result = DescriberChain([only], escalate_species=["cat"]).describe(REQUEST)
    assert result.path == "only:found"


def test_example_config_species_escalation() -> None:
    from blink_describer.config import load_config

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    assert config.pipeline is not None
    assert config.pipeline.escalate_species == ["cat", "dog", "other"]
