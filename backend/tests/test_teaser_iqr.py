"""IQR in teaser mode: Block B anchors, Block E scenario context, motifs, 2 moments."""

from __future__ import annotations

import json

import pytest

from app.disclosure_router.api import check_teaser_ready
from app.evaluation import sic_key_files
from app.evaluation.iqr_schema import DimensionAssessment, Moment, SessionEvaluation, Transcript, Turn
from app.evaluation.sic_key_files import load_scenario_config

SCENARIO = "teaser_study_that_stalled"
DIMS = [
    "framing_and_stakeholder_fit",
    "question_quality_and_precision",
    "probing_and_follow_up_depth",
    "listening_interpretation_and_stewardship",
]


def test_block_e_is_the_spec_text_verbatim():
    text = "\n".join(load_scenario_config(SCENARIO)["iqr_scenario_context"])
    assert text.startswith("SCENARIO CONTEXT (teaser):")
    for line in (
        "This was a five-minute teaser interview, ended by a timer or by the student.",
        "do not penalize a missing closing,",
        "the format, not a reaction to the student.",
        "Do not credit or penalize coverage of topics outside the assigned goal.",
        "The student was told to introduce themselves.",
        "Return two moments. Return one only if the transcript holds a single",
    ):
        assert line in text


def test_anchors_are_alexs_with_she_her_and_two_moments():
    cfg = load_scenario_config(SCENARIO)
    raw = json.dumps(cfg["iqr_rapport_anchors"]).lower()
    assert "she " in raw and " he " not in raw and " his " not in raw and " him " not in raw
    assert cfg["max_moments"] == 2 and cfg["persona_id"] == "alex_martinez"


def test_missing_config_fails_startup_check(monkeypatch, tmp_path):
    monkeypatch.setattr(sic_key_files, "SCENARIO_CONFIGS_DIR", tmp_path)
    with pytest.raises(FileNotFoundError):
        load_scenario_config(SCENARIO)
    with pytest.raises(FileNotFoundError):
        check_teaser_ready()


# --- What the judge receives, and the moment cap --------------------------------


def _moment(i: int) -> Moment:
    return Moment(
        headline=f"m{i}", dimension="probing_and_follow_up_depth", persona_offered=None,
        student_quote="q", what_it_produced="p", produced_label="you_learned", outcome="o",
        outcome_kind="go_further", out_of_reach_item=None, technique_id=None,
    )


def _result(n_moments: int) -> SessionEvaluation:
    return SessionEvaluation(
        metadata={},
        dimensions=[DimensionAssessment(dimension=d, score=6, assessment="a") for d in DIMS],
        overall_score=6, skill_label="x", moments=[_moment(i) for i in range(n_moments)],
    )


@pytest.fixture
def judge(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")  # builds the client; no call is made
    from app.evaluation.iqr_scorer import IQRScorer

    scorer = IQRScorer()
    seen: list = []

    class FakeChain:
        async def ainvoke(self, chain_input, config=None):
            seen.append(chain_input)
            return _result(3)

    scorer._chain = FakeChain()
    return scorer, seen


def _transcript(scenario_id=None) -> Transcript:
    meta = {"persona_key": "alex_martinez", "session_id": "s"}
    if scenario_id:
        meta["scenario_id"] = scenario_id
    return Transcript(metadata=meta, turns=[Turn(turn_id=1, speaker="Student", text="Hi")])


async def test_teaser_judge_gets_blocks_b_c_e_and_two_moments(judge):
    scorer, seen = judge
    result = await scorer.evaluate(_transcript(SCENARIO))
    inp = seen[0]
    assert inp["scenario_context"].startswith("SCENARIO CONTEXT (teaser):")
    assert "staff capacity" in inp["motifs_context"] and "false permanence" in inp["motifs_context"]
    assert "What a wall would promise" in inp["catalogue_items"]
    assert "Rapport with Alex" in inp["persona_rapport_anchors"]
    assert len(result.moments) == 2
    assert result.metadata["scenario_id"] == SCENARIO


async def test_block_e_sits_right_after_the_motifs(judge):
    scorer, _ = judge
    system = scorer._build_chain(scorer._llm).first.messages[0].prompt.template
    assert system.index("{motifs_context}") < system.index("{scenario_context}") < system.index("{catalogue_items}")


async def test_students_get_no_block_e_and_keep_three_moments(judge):
    scorer, seen = judge
    result = await scorer.evaluate(_transcript())
    assert seen[0]["scenario_context"] == ""
    assert "Political Cycle" in seen[0]["catalogue_items"]  # the 15-item key
    assert len(result.moments) == 3
