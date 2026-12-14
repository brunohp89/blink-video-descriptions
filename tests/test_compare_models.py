from __future__ import annotations

import csv
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from experiments import compare_models

from blink_describer.config import AppConfig, load_config
from blink_describer.describers.base import BaseDescriber, DescribeRequest, RawResponse, Usage
from blink_describer.storage import Database, FeedbackFacts

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 7, 3, 0, tzinfo=UTC)  # 22:00 New York: night rules apply


def _answer(animals: list[str], people: int = 0) -> str:
    return json.dumps({
        "summary": "Qualcosa si muove.", "people_count": people, "people_indoor_visible": 0,
        "vehicles": [], "animals": animals, "package": False, "activity": "passing",
        "unusual": False, "confidence": 0.8,
    })  # fmt: skip


class FakeDescriber(BaseDescriber):
    provider = "fake"

    def __init__(self, name: str, answers: dict[str, str]) -> None:
        super().__init__(name, "fake-model", "video")
        self.answers = answers
        self.calls: list[str] = []

    def is_available(self) -> bool:
        return True

    def _call(self, request: DescribeRequest) -> RawResponse:
        self.calls.append(request.clip_path.name)
        return RawResponse(self.answers[request.clip_path.name], Usage(1000, 200))

    def _cost_usd(self, usage: Usage) -> float:
        return 0.001


def _setup(tmp_path: Path, clip: Path) -> tuple[AppConfig, Database]:
    base = load_config(ROOT / "config.example.yaml")
    config = base.model_copy(
        update={"paths": base.paths.model_copy(update={"data_dir": tmp_path / "data"})}
    )
    db = Database(config.paths.db_path)
    folder = config.paths.archive_dir / "2026" / "12" / "06"
    folder.mkdir(parents=True)
    facts = [
        # clip1: a fox, rated wrong (the model said cat); clip2: empty, rated right by two
        # people who disagree; clip3: rated but its file is gone.
        [(False, FeedbackFacts(0, 0, ("fox",), False, False, False), "era una volpe", "Bruno")],
        [
            (True, FeedbackFacts(0, 0, (), False, False, False), None, "Bruno"),
            (False, FeedbackFacts(1, 0, (), False, False, False), "c'era il postino", "Kelly"),
        ],
        [(True, FeedbackFacts(0, 0, (), False, False, False), None, "Bruno")],
    ]
    for n, ratings in enumerate(facts, start=1):
        target = folder / f"03-0{n}-00_Deck_00{n}.mp4"
        shutil.copy2(clip, target)
        clip_id = db.add_clip(
            camera="Deck", recorded_at_utc=T0 + timedelta(minutes=n), duration_s=4.0,
            rel_path=f"blink/{n}.mp4", archive_path=target, size_bytes=1, sha256="x",
            source="t", now=T0,
        )  # fmt: skip
        for i, (correct, fact, note, author) in enumerate(ratings):
            db.add_feedback(clip_id, None, correct, fact, note, T0 + timedelta(hours=i), author)
        if n == 3:
            target.unlink()
    return config, db


def test_rated_clips_latest_rating_conflicts_and_missing_files(
    tmp_path: Path, synthetic_clip: Path
) -> None:
    config, db = _setup(tmp_path, synthetic_clip)
    clips = compare_models.rated_clips(db.feedback_list(), config.paths.archive_dir)
    assert [c.rel_path for c in clips] == [
        "2026/12/06/03-02-00_Deck_002.mp4", "2026/12/06/03-01-00_Deck_001.mp4",
    ]  # fmt: skip
    empty, fox = clips
    assert empty.conflict and empty.label.people_outside == 1  # Kelly rated last
    assert fox.label.animals == frozenset({"fox"}) and not fox.conflict
    only_wrong = compare_models.rated_clips(db.feedback_list(), config.paths.archive_dir, "wrong")
    assert len(only_wrong) == 2  # both latest ratings are 👎
    assert compare_models.rated_clips(db.feedback_list(), config.paths.archive_dir, "correct") == []
    db.close()


def test_cost_estimate() -> None:
    config = load_config(ROOT / "config.example.yaml")
    assert compare_models.estimate_cost(config, "lmstudio_pc", 100) is None
    hydrogen = compare_models.estimate_cost(config, "gemini_hydrogen_video", 100) or 0
    haiku = compare_models.estimate_cost(config, "claude_haiku_frames", 100) or 0
    carbon = compare_models.estimate_cost(config, "gemini_carbon_video", 100) or 0
    assert haiku < hydrogen < carbon < 5  # cents to a few dollars for 100 clips


def test_full_run_scores_resumes_and_writes_labels(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    config, db = _setup(tmp_path, synthetic_clip)
    db.close()
    good = FakeDescriber("good", {
        "03-01-00_Deck_001.mp4": _answer(["fox"]), "03-02-00_Deck_002.mp4": _answer([], people=1),
    })  # fmt: skip
    bad = FakeDescriber("bad", {
        "03-01-00_Deck_001.mp4": _answer(["cat"]), "03-02-00_Deck_002.mp4": _answer([]),
    })  # fmt: skip
    monkeypatch.setattr(compare_models, "load_config", lambda path: config)
    monkeypatch.setattr(compare_models, "_build_describers", lambda cfg, names: [good, bad])
    config.describers["good"] = config.describers["gemini_hydrogen_video"]
    config.describers["bad"] = config.describers["claude_haiku_frames"]
    out = tmp_path / "results" / "round6"
    args = ["--backends", "good,bad", "--out", str(out), "--yes", "--env-file", "none"]

    assert compare_models.run(args) == 0
    printed = capsys.readouterr().out
    assert "Rated clips in the archive: 2 (2 👎, 0 👍), 1 with raters disagreeing" in printed
    assert "good" in printed and "exact 1/1" in printed and "exact 0/1" in printed
    with out.with_suffix(".csv").open(encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 4 and {r["backend"] for r in rows} == {"good", "bad"}
    assert rows[0]["recorded_at_local"].startswith("2026-12-06T22:")  # real time from the DB
    labels = (tmp_path / "results" / "round6_labels.csv").read_text(encoding="utf-8-sig")
    assert "era una volpe" in labels and "c'era il postino" in labels
    metrics = (tmp_path / "results" / "round6_metrics.csv").read_text(encoding="utf-8-sig")
    assert "person_outside" in metrics

    # Interrupted and run again: nothing is called twice.
    assert compare_models.run(args) == 0
    assert len(good.calls) == 2 and len(bad.calls) == 2
    assert "4 clip x backend pairs were already" in capsys.readouterr().out


def _record(note: str, **facts: Any) -> Any:
    from blink_describer.storage import FeedbackRecord

    base = {"people_outside": 0, "people_inside": 0, "animals": (), "vehicles": False,
            "package": False, "unusual": False}  # fmt: skip
    return FeedbackRecord(
        clip_id=7, description_id=None, created_at=T0, correct=False,
        facts=FeedbackFacts(**{**base, **facts}), note=note, author="Bruno", camera="Deck",
        recorded_at_utc=T0,
    )  # fmt: skip


def test_note_issues_flag_contradictions_and_respect_negations() -> None:
    issues = compare_models.note_issues
    assert issues(_record("era una volpe")) == [
        "il commento cita «volpe» ma tra gli animali non c'è fox"
    ]
    assert issues(_record("era una volpe", animals=("fox",))) == []
    assert issues(_record("è il nostro bassotto, non un gatto", animals=("dog",))) == []
    assert "cita «bassotto»" in issues(_record("è il nostro bassotto, non un gatto"))[0]
    assert issues(_record("c'era il postino con un pacco")) == [
        "il commento cita una persona ma persone fuori e dentro sono 0",
        "il commento cita un pacco o una consegna ma il campo pacco è no",
    ]
    assert issues(_record("nessuna persona, solo vento")) == []
    assert issues(_record("Kelly in terrazza"), ["Kelly"]) == [
        "il commento cita una persona ma persone fuori e dentro sono 0"
    ]
    assert issues(_record("una macchina passa vicino al cancello")) == [
        "il commento cita un veicolo ma il campo veicoli è vuoto"
    ]
    assert issues(_record("non c'era nulla, falso allarme", people_outside=1)) == [
        "il commento dice che non c'era nulla ma i campi segnano qualcosa"
    ]
    assert issues(_record("")) == [] and issues(_record("descrizione troppo lunga")) == []


def test_check_notes_lists_ratings_to_fix(
    tmp_path: Path, synthetic_clip: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    config, db = _setup(tmp_path, synthetic_clip)
    db.close()
    config = config.model_copy(
        update={"web": config.web.model_copy(update={"base_url": "https://blink.test"})}
        if config.web
        else {}
    )
    monkeypatch.setattr(compare_models, "load_config", lambda path: config)
    args = ["--backends", "gemini_hydrogen_video", "--check-notes", "--env-file", "none"]
    assert compare_models.run(args) == 0
    out = capsys.readouterr().out
    # clip1: "era una volpe" with fox in the fields is fine; clip2: Kelly wrote "c'era il
    # postino" and set one person outside: consistent too.
    assert "Comments: consistent with the rated fields." in out


def test_check_notes_prints_link_to_fix(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    config = load_config(ROOT / "config.example.yaml")
    clip = compare_models.RatedClip(
        "2026/12/06/a.mp4", Path("a.mp4"), None,  # type: ignore[arg-type]
        _record("c'era il postino"), conflict=False,
    )  # fmt: skip
    assert compare_models.print_note_issues([clip], config) == 1
    out = capsys.readouterr().out
    assert "«c'era il postino»" in out and "campi: fuori 0, dentro 0" in out
    assert "/clip/7" in out
