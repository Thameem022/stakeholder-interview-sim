"""Technique library v1.0.0: the allowed list, rendering, validation, the retry."""

from __future__ import annotations

import json

import pytest

from app.evaluation import technique_library as tl
from app.evaluation.iqr_schema import DimensionAssessment, Moment, SessionEvaluation, Transcript, Turn

ALEX = "alex_martinez"
DIMS = [
    "framing_and_stakeholder_fit",
    "question_quality_and_precision",
    "probing_and_follow_up_depth",
    "listening_interpretation_and_stewardship",
]
ALEX_SAID = "We have a coordination meeting with Public Works every time it floods."


def _moment(tid=None, **slots) -> Moment:
    return Moment(
        headline="h", dimension="probing_and_follow_up_depth", persona_offered=None,
        student_quote="q", what_it_produced="p", produced_label="you_learned", outcome="o",
        outcome_kind="go_further", out_of_reach_item=None, technique_id=tid, technique_slots=slots,
    )


# --- The library file -------------------------------------------------------------


def test_library_loads_and_has_18_techniques():
    lib = tl.load_library()
    assert lib["version"] == tl.LIBRARY_VERSION == "1.0.0"
    assert len(lib["techniques"]) == 18


def test_missing_library_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(tl, "LIBRARY_DIR", tmp_path)
    tl.load_library.cache_clear()
    try:
        with pytest.raises(FileNotFoundError):
            tl.load_library()
    finally:
        monkeypatch.undo()
        tl.load_library.cache_clear()


def test_broken_library_fails(monkeypatch, tmp_path):
    lib = json.loads((tl.LIBRARY_DIR / "v1.0.0" / "library.json").read_text())
    lib["techniques"][0]["stem"] = "Ask about {nonsense}."
    (tmp_path / "v1.0.0").mkdir()
    (tmp_path / "v1.0.0" / "library.json").write_text(json.dumps(lib))
    monkeypatch.setattr(tl, "LIBRARY_DIR", tmp_path)
    tl.load_library.cache_clear()
    try:
        with pytest.raises(ValueError, match="unknown slots"):
            tl.load_library()
    finally:
        monkeypatch.undo()
        tl.load_library.cache_clear()


# --- The allowed list ---------------------------------------------------------------


def test_alex_never_gets_an_avoid_technique():
    ids = {t["id"] for t in tl.allowed_techniques(ALEX)}
    assert "test_the_claim" not in ids
    assert len(ids) == 17


def test_unknown_persona_falls_back_to_the_full_library(caplog):
    assert len(tl.allowed_techniques("someone_new")) == 18
    assert "full library" in caplog.text


def test_block_lists_ids_and_guidance_but_not_student_text():
    block = tl.build_technique_block(ALEX, ["follow_the_hint"])
    assert "test_the_claim" not in block
    assert "follow_the_hint" in block and "preferred for this scenario" in block
    assert "caution for Alex" in block
    lib = {t["id"]: t for t in tl.load_library()["techniques"]}
    assert lib["follow_the_hint"]["why_it_works"] not in block
    assert lib["follow_the_hint"]["example"] not in block


# --- Rendering and validation -------------------------------------------------------------


def test_render_fills_the_stem_from_the_library():
    m = _moment("follow_the_hint", their_words="coordination meeting with Public Works")
    assert tl.apply_techniques([m], ALEX, [ALEX_SAID], 6.0) == []
    assert m.technique_name == "Follow the hint"
    assert "“coordination meeting with Public Works”" in m.technique_stem
    assert "Alex" in m.technique_stem and "{" not in m.technique_stem
    assert m.technique_example and m.technique_why_it_works


def test_judge_written_text_is_replaced():
    m = _moment("check_the_role")
    m.technique_name, m.technique_stem = "Made up", "Made up"
    tl.apply_techniques([m], ALEX, [ALEX_SAID], 6.0)
    assert m.technique_name == "Name the role, then check it"


def test_avoid_technique_is_removed():
    m = _moment("test_the_claim", claim="the plan is on hold")
    problems = tl.apply_techniques([m], ALEX, [ALEX_SAID], 6.0)
    assert m.technique_id is None and m.technique_name == "" and problems


def test_paraphrased_their_words_is_removed():
    m = _moment("follow_the_hint", their_words="a meeting about floods")
    tl.apply_techniques([m], ALEX, [ALEX_SAID], 6.0)
    assert m.technique_id is None and m.technique_name == ""


def test_their_words_tolerates_curly_quotes_and_spacing():
    m = _moment("follow_the_hint", their_words="“Coordination  meeting”")
    tl.apply_techniques([m], ALEX, [ALEX_SAID], 6.0)
    assert m.technique_name == "Follow the hint"


def test_their_words_must_be_the_personas_not_the_students():
    m = _moment("follow_the_hint", their_words="why is it stalled")
    tl.apply_techniques([m], ALEX, [ALEX_SAID], 6.0)
    assert m.technique_id is None


def test_missing_slot_is_removed():
    m = _moment("ask_the_mechanism")
    tl.apply_techniques([m], ALEX, [ALEX_SAID], 6.0)
    assert m.technique_id is None


def test_duplicates_are_removed():
    a, b = _moment("check_the_role"), _moment("check_the_role")
    tl.apply_techniques([a, b], ALEX, [ALEX_SAID], 6.0)
    assert a.technique_name and b.technique_id is None and b.technique_name == ""


def test_one_advanced_technique_when_struggling():
    a = _moment("name_the_tension", tension="buying time versus a lasting fix")
    b = _moment("hypothetical_frame", topic="the wall")
    tl.apply_techniques([a, b], ALEX, [ALEX_SAID], 4.5)
    assert a.technique_name and b.technique_id is None


def test_two_advanced_techniques_when_not_struggling():
    a = _moment("name_the_tension", tension="buying time versus a lasting fix")
    b = _moment("hypothetical_frame", topic="the wall")
    tl.apply_techniques([a, b], ALEX, [ALEX_SAID], 7.0)
    assert a.technique_name and b.technique_name


def test_no_technique_is_fine():
    m = _moment(None)
    assert tl.apply_techniques([m], ALEX, [ALEX_SAID], 6.0) == []
    assert m.technique_name == "" and m.technique_slots == {}


def test_judge_schema_hides_server_fields():
    schema = json.dumps(SessionEvaluation.model_json_schema())
    assert "technique_id" in schema and "technique_slots" in schema
    assert "technique_name" not in schema and "technique_why_it_works" not in schema


# --- The scorer: preferred moves, retry, version ------------------------------------------


def _result(*moments) -> SessionEvaluation:
    return SessionEvaluation(
        metadata={},
        dimensions=[DimensionAssessment(dimension=d, score=6, assessment="a") for d in DIMS],
        overall_score=6, skill_label="x", moments=list(moments),
    )


@pytest.fixture
def judge(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    from app.evaluation.iqr_scorer import IQRScorer

    scorer = IQRScorer()
    seen: list = []
    answers: list = []

    class FakeChain:
        async def ainvoke(self, chain_input, config=None):
            seen.append(chain_input)
            return answers.pop(0)

    scorer._chain = FakeChain()
    return scorer, seen, answers


def _transcript(scenario_id=None) -> Transcript:
    meta = {"persona_key": ALEX, "session_id": "s"}
    if scenario_id:
        meta["scenario_id"] = scenario_id
    return Transcript(metadata=meta, turns=[
        Turn(turn_id=1, speaker="Student", text="Why is it stalled?"),
        Turn(turn_id=2, speaker="Alex Martinez", text=ALEX_SAID),
    ])


async def test_scorer_uses_v4_and_sends_the_teaser_preferred_moves(judge):
    scorer, seen, answers = judge
    answers.append(_result(_moment("follow_the_hint", their_words="coordination meeting with Public Works")))
    result = await scorer.evaluate(_transcript("teaser_study_that_stalled"))
    assert scorer.prompt_version == "v4"
    block = seen[0]["techniques"]
    for tid in ("how_not_why", "follow_the_hint", "ask_the_mechanism", "name_the_tension"):
        assert f"{tid} —" in block
    assert block.count("preferred for this scenario") == 4
    assert result.moments[0].technique_name == "Follow the hint"
    assert result.metadata["technique_library_version"] == "1.0.0"


async def test_invalid_id_retries_once_then_keeps_valid_answer(judge):
    scorer, seen, answers = judge
    answers += [_result(_moment("rewind_to_the_moment")), _result(_moment("check_the_role"))]
    result = await scorer.evaluate(_transcript())
    assert len(seen) == 2
    assert seen[0]["retry_note"] == "" and "rewind_to_the_moment" in seen[1]["retry_note"]
    assert result.moments[0].technique_name == "Name the role, then check it"


async def test_still_invalid_after_retry_renders_without_technique(judge):
    scorer, seen, answers = judge
    answers += [_result(_moment("test_the_claim", claim="c")), _result(_moment("test_the_claim", claim="c"))]
    result = await scorer.evaluate(_transcript())
    assert len(seen) == 2
    assert result.moments[0].technique_id is None and result.moments[0].technique_name == ""
    assert result.moments[0].headline == "h"  # the moment itself stays


async def test_valid_answer_is_not_retried(judge):
    scorer, seen, answers = judge
    answers.append(_result(_moment(None)))
    await scorer.evaluate(_transcript())
    assert len(seen) == 1


# --- The teaser key's library ids ------------------------------------------------


def test_teaser_key_ids_are_strong_for_alex():
    key = json.loads((tl.Path(__file__).parents[1] / "app/evaluation/sic_keys/alex_martinez_teaser_sic_key.json").read_text())
    lib = {t["id"]: t for t in tl.load_library()["techniques"]}
    ids = [i["opening_move"]["library_id"] for i in key["sic_catalog"]]
    assert ids == ["how_not_why", "follow_the_hint", "ask_the_mechanism", "name_the_tension"]
    assert all(lib[i]["persona_fit"]["alex"] == "strong" for i in ids)


# --- Teaser: a strong interview gets 0-1 techniques ------------------------------------


def _scored(score, *moments) -> SessionEvaluation:
    r = _result(*moments)
    r.dimensions = [DimensionAssessment(dimension=d, score=score, assessment="a") for d in DIMS]
    return r


def _went_further(tid, **slots) -> Moment:
    m = _moment(tid, **slots)
    m.outcome_kind = "go_further"
    return m


def _missed(tid, **slots) -> Moment:
    m = _moment(tid, **slots)
    m.outcome_kind = "out_of_reach"
    return m


async def test_teaser_strong_run_keeps_one_technique_on_the_miss(judge):
    scorer, _, answers = judge
    answers.append(_scored(8, _went_further("check_the_role"), _missed("trace_it_forward", topic="the wall")))
    result = await scorer.evaluate(_transcript("teaser_study_that_stalled"))
    assert result.overall_score >= 8.0
    assert [m.technique_id for m in result.moments] == [None, "trace_it_forward"]
    assert result.moments[0].technique_name == ""


async def test_teaser_below_strong_keeps_both(judge):
    scorer, _, answers = judge
    answers.append(_scored(7, _went_further("check_the_role"), _missed("trace_it_forward", topic="the wall")))
    result = await scorer.evaluate(_transcript("teaser_study_that_stalled"))
    assert [m.technique_id for m in result.moments] == ["check_the_role", "trace_it_forward"]


async def test_pilot_strong_run_is_not_capped(judge):
    scorer, _, answers = judge
    answers.append(_scored(9, _went_further("check_the_role"), _missed("trace_it_forward", topic="the wall")))
    result = await scorer.evaluate(_transcript())
    assert all(m.technique_name for m in result.moments)
