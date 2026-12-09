from __future__ import annotations

import pytest

from blink_describer.describers.schema import (
    InvalidDescriptionError,
    description_json_schema,
    parse_description,
)
from tests.conftest import VALID_JSON


def test_parse_plain_json_normalises_tags() -> None:
    desc = parse_description(VALID_JSON)
    assert desc.activity == "delivery"
    assert desc.vehicles == ["van"]
    assert desc.package is True


def test_parse_fenced_json_with_preamble() -> None:
    text = f"Here is the result:\n```json\n{VALID_JSON}\n```"
    assert parse_description(text).people_count == 1


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no json here",
        '{"summary": "x"}',
        VALID_JSON.replace('"delivery"', '"dancing"'),
        VALID_JSON.replace("0.9", "1.5"),
        VALID_JSON.replace("}", ', "extra": 1}'),
        VALID_JSON.replace('"people_indoor_visible": 0, ', ""),
    ],
)
def test_invalid_outputs(text: str) -> None:
    with pytest.raises(InvalidDescriptionError):
        parse_description(text)


def test_schema_is_strict() -> None:
    schema = description_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])


def test_indoor_people_alone_allow_activity_none() -> None:
    text = (
        '{"summary": "Una persona è visibile dentro casa.", "people_count": 0, '
        '"people_indoor_visible": 1, "vehicles": [], "animals": [], "package": false, '
        '"activity": "none", "unusual": false, "confidence": 0.8}'
    )
    assert parse_description(text).people_indoor_visible == 1


def test_prompt_counts_garage_interior_as_watched_area() -> None:
    from blink_describer.describers.prompt import SYSTEM_PROMPT

    assert "inside of the garage" in SYSTEM_PROMPT
    assert "inside a vehicle" in SYSTEM_PROMPT


def test_activity_none_with_subjects_becomes_other() -> None:
    text = (
        '{"summary": "Un cane è sulla terrazza.", "people_count": 0, '
        '"people_indoor_visible": 1, "vehicles": [], "animals": ["cane"], "package": false, '
        '"activity": "none", "unusual": false, "confidence": 0.8}'
    )
    desc = parse_description(text)
    assert desc.activity == "other"
    assert desc.animals == ["dog"]


def test_tag_aliases() -> None:
    text = VALID_JSON.replace('"vehicles": ["Van"]', '"vehicles": ["furgone", "Macchina"]')
    assert parse_description(text).vehicles == ["van", "car"]


def test_prompt_guards_against_household_priming() -> None:
    from blink_describer.describers.prompt import SYSTEM_PROMPT

    assert "never report an animal because the notes say" in SYSTEM_PROMPT
    assert "Do not list pets seen only inside the house" in SYSTEM_PROMPT


def test_summary_must_be_italian() -> None:
    import json

    import pytest

    from blink_describer.describers.schema import (
        InvalidDescriptionError,
        foreign_words,
        parse_description,
    )

    italian = [
        "Una persona tiene in mano un oggetto all'ingresso del garage e si allontana.",
        "Un uomo e una donna escono dalla porta a vetri sulla terrazza.",
        "Uno scoiattolo corre sulla scala della terrazza vicino al cane.",
        "Nessuna attività rilevante.",
        "Un corriere lascia un pacco davanti alla porta del garage.",
    ]
    for text in italian:
        assert len(foreign_words(text)) < 2, text

    answer = {
        "summary": "Una persona tiene un objeto en la entrada del garaje y se retira.",
        "people_count": 1, "people_indoor_visible": 0, "vehicles": [], "animals": [],
        "package": False, "activity": "other", "unusual": False, "confidence": 0.8,
    }  # fmt: skip
    with pytest.raises(InvalidDescriptionError, match="not in Italian"):
        parse_description(json.dumps(answer))
    english = {**answer, "summary": "A person walks near the door with a dog."}
    with pytest.raises(InvalidDescriptionError):
        parse_description(json.dumps(english))
