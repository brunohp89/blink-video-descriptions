from __future__ import annotations

from pathlib import Path

import pytest

from blink_describer.evaluation import (
    LabelError,
    Observation,
    find_label,
    load_labels,
    score,
    write_label_template,
)


def _obs(**flags: bool) -> Observation:
    base = dict.fromkeys(
        ["person_outside", "person_inside", "animal", "vehicle", "package", "notify"], False
    )
    base.update(flags)
    return Observation(**base)


def test_template_then_load(tmp_path: Path) -> None:
    path = tmp_path / "labels.csv"
    write_label_template(path, ["blink/26-12/26-12-05/00-06-04_Deck_015.mp4"])
    with pytest.raises(LabelError, match="already exists"):
        write_label_template(path, [])
    text = path.read_text(encoding="utf-8-sig").replace(
        "00-06-04_Deck_015.mp4,,,,,,,", "00-06-04_Deck_015.mp4,0,1,dog; Cat,,no,,owner inside"
    )
    path.write_text(text, encoding="utf-8")
    labels = load_labels(path)
    label = labels["blink/26-12/26-12-05/00-06-04_Deck_015.mp4"]
    assert label.people_inside == 1
    assert label.animals == frozenset({"dog", "cat"})
    assert not label.package


def test_find_label_by_unique_file_name(tmp_path: Path) -> None:
    path = tmp_path / "labels.csv"
    write_label_template(path, ["a/00-06-04_Deck_015.mp4"])
    labels = load_labels(path)
    assert find_label(labels, "a\\00-06-04_Deck_015.mp4") is not None
    assert find_label(labels, "other/00-06-04_Deck_015.mp4") is not None
    assert find_label(labels, "x.mp4") is None


def test_bad_values_are_reported(tmp_path: Path) -> None:
    path = tmp_path / "labels.csv"
    path.write_text(
        "clip,people_outside,people_inside,animals,vehicles,package,unusual,notes\n"
        "a.mp4,two,0,,,0,0,\n",
        encoding="utf-8",
    )
    with pytest.raises(LabelError, match=r"labels\.csv:2"):
        load_labels(path)


def test_score_precision_recall() -> None:
    rows = [
        ("m", _obs(person_outside=True), _obs(person_outside=True)),
        ("m", _obs(person_outside=True), _obs()),
        ("m", _obs(), _obs(person_outside=True)),
        ("m", _obs(), _obs()),
        ("m", _obs(), None),
    ]
    result = score(rows)["m"]
    check = result.checks["person_outside"]
    assert (check.tp, check.fp, check.fn, check.tn) == (1, 1, 1, 1)
    assert check.precision == 0.5 and check.recall == 0.5
    assert result.failed == 1
    assert result.checks["package"].precision is None


def test_excel_italian_semicolon_csv(tmp_path: Path) -> None:
    path = tmp_path / "labels.csv"
    path.write_text(
        "clip;people_outside;people_inside;animals;vehicles;package;unusual;notes\n"
        'blink/26-12/26-12-05/13-37-33_Garage_028.mp4;1;0;;car;FALSO;falso;"auto; garage"\n',
        encoding="utf-8-sig",
    )
    label = load_labels(path)["blink/26-12/26-12-05/13-37-33_Garage_028.mp4"]
    assert label.people_outside == 1
    assert label.vehicles == frozenset({"car"})
    assert not label.package


def test_zero_and_no_mean_no_tags(tmp_path: Path) -> None:
    path = tmp_path / "labels.csv"
    path.write_text(
        "clip,people_outside,people_inside,animals,vehicles,package,unusual,notes\n"
        "a.mp4,0,0,0,no,0,0,\n"
        "b.mp4,0,0,Dog; squirrel,-,0,0,\n",
        encoding="utf-8",
    )
    labels = load_labels(path)
    assert labels["a.mp4"].animals == frozenset()
    assert labels["a.mp4"].vehicles == frozenset()
    assert labels["b.mp4"].animals == frozenset({"dog", "squirrel"})
    assert labels["b.mp4"].vehicles == frozenset()
