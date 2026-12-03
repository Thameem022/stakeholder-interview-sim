"""SES teaser answer key: content, loading, and which sessions use it."""

from __future__ import annotations

import json

import pytest

from app.disclosure_router.api import check_teaser_ready, session_scenario_id
from app.disclosure_router.schema import load_map
from app.evaluation import sic_key_files
from app.evaluation.iqr_scorer import _build_catalogue_block, _load_strong_interview_motifs, _read_sic_key
from app.evaluation.sic_key_files import SIC_KEYS_DIR, load_scenario_key, sic_key_path

PERSONA = "alex_martinez"
SCENARIO = "teaser_study_that_stalled"
SPEC_ITEMS = {
    "alex_teaser_t1_formal_path": (1, "fact", "The formal path", "ask", "alex_m_t1_institutional_process"),
    "alex_teaser_t2_staff_time": (2, "fact", "Staff time", "ask", "alex_m_t2_capacity"),
    "alex_teaser_t2_approval_appetite": (2, "fact", "What can win approval", "ask", "alex_m_t2_political_cycle"),
    "alex_teaser_t3_false_permanence": (3, "signal", "What a wall would promise", "outright", "alex_m_t3_false_security"),
}


@pytest.fixture
def key() -> dict:
    return load_scenario_key(PERSONA, SCENARIO)


# --- Content matches the spec -------------------------------------------------


def test_key_has_exactly_the_four_spec_items(key):
    items = {i["chunk_id"]: i for i in key["sic_catalog"]}
    assert set(items) == set(SPEC_ITEMS)
    for cid, (tier, typ, label, group, source) in SPEC_ITEMS.items():
        i = items[cid]
        assert (i["tier"], i["type"], i["display_label"], i["report_group"], i["derived_from"]) == (
            tier, typ, label, group, source
        )


def test_derived_from_items_exist_in_alexs_full_key(key):
    full = {i["chunk_id"] for i in json.loads(sic_key_path(PERSONA).read_text())["sic_catalog"]}
    assert {i["derived_from"] for i in key["sic_catalog"]} <= full


def test_grading_rules_motifs_and_policy(key):
    assert key["grading_rules"]["tier_2_requires_gate"] is True
    assert _load_strong_interview_motifs(key) == ["staff capacity", "incremental approval logic", "false permanence"]
    assert "pressing_for_positions" in key["omission_policy"]["do_not_reward"]
    assert key["omission_policy"]["tier_3_not_accessed_is_not_failure"] is True


def test_spec_annotations_are_stripped_and_cues_match_the_spec(key):
    assert all("_cue_sources" not in i for i in key["sic_catalog"])
    items = {i["chunk_id"]: i for i in key["sic_catalog"]}
    assert "surfacing_cues" not in items["alex_teaser_t1_formal_path"]
    assert len(items["alex_teaser_t2_staff_time"]["surfacing_cues"]) == 4
    assert len(items["alex_teaser_t2_approval_appetite"]["surfacing_cues"]) == 4
    t3 = items["alex_teaser_t3_false_permanence"]
    assert len(t3["surfacing_cues"]) == 6
    assert set(t3["credit_modes"]) == {"explicit_acknowledgment", "indirect_acknowledgment", "reflective_silence"}
    assert set(t3["omission_interpretation"]) == {"insufficient_framing", "appropriate_non_disclosure"}


def test_every_item_has_a_move_and_a_description(key):
    for i in key["sic_catalog"]:
        assert i["opening_move"]["move"] and i["opening_move"]["example"]
        assert i["suggested_follow_up"] == i["opening_move"]["example"]
        assert i["report_description"]
        assert "library_id" in i["opening_move"]  # proposed library ids (JMD to confirm)


def test_pronouns_are_she(key):
    assert key["pronouns"].startswith("she")
    assert " he " not in json.dumps(key).lower()


def test_key_items_match_the_disclosure_map(key):
    assert {i["chunk_id"] for i in key["sic_catalog"]} == {i.chunk_id for i in load_map("alex_teaser").items}
    check_teaser_ready()


# --- Loading never falls back --------------------------------------------------


def test_unknown_scenario_raises():
    with pytest.raises(KeyError):
        sic_key_path(PERSONA, "no_such_scenario")


def test_missing_teaser_key_fails_and_never_falls_back(monkeypatch, tmp_path):
    (tmp_path / f"{PERSONA}_sic_key.json").write_text((SIC_KEYS_DIR / f"{PERSONA}_sic_key.json").read_text())
    monkeypatch.setattr(sic_key_files, "SIC_KEYS_DIR", tmp_path)
    with pytest.raises(FileNotFoundError):
        load_scenario_key(PERSONA, SCENARIO)
    with pytest.raises(FileNotFoundError):
        check_teaser_ready()


def test_key_for_another_persona_is_rejected(monkeypatch, tmp_path, key):
    bad = dict(key, persona_id="sarah_donnelly")
    (tmp_path / "alex_martinez_teaser_sic_key.json").write_text(json.dumps(bad))
    monkeypatch.setattr(sic_key_files, "SIC_KEYS_DIR", tmp_path)
    with pytest.raises(ValueError):
        load_scenario_key(PERSONA, SCENARIO)


def test_iqr_reads_the_teaser_key_for_teaser_sessions():
    teaser = _read_sic_key(PERSONA, SCENARIO)
    assert len(teaser["sic_catalog"]) == 4
    block = _build_catalogue_block(teaser)
    assert "What a wall would promise" in block and "Staff Capacity" not in block
    assert len(_read_sic_key(PERSONA)["sic_catalog"]) == 15  # students unchanged


def test_session_scenario_only_for_routed_sessions():
    assert session_scenario_id({"disclosure_router": {"scenario": "alex_teaser", "state": {}}}) == SCENARIO
    assert session_scenario_id(json.dumps({"disclosure_router": {"scenario": "alex_teaser"}})) == SCENARIO
    assert session_scenario_id({}) is None
    assert session_scenario_id(None) is None
    assert session_scenario_id({"trial": True}) is None


# --- SICScorer with the teaser key ---------------------------------------------


@pytest.fixture
def scorer(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")  # constructs the client; no call is made
    from app.evaluation.sic_scorer import SICScorer

    return SICScorer()


def test_rubric_lists_only_the_teaser_items_with_the_tier_2_gate(scorer, key):
    rubric = scorer._build_rubric_text(
        key["sic_catalog"], key["omission_policy"], key["persona_name"], key["archetype"], key["grading_rules"]
    )
    for cid in SPEC_ITEMS:
        assert f"chunk_id: {cid}" in rubric
    assert "alex_m_" not in rubric
    assert "Tier 2 gate" in rubric
    assert "reflective_silence" in rubric


async def test_teaser_evaluate_carries_display_fields_and_skips_enrichment(scorer, monkeypatch):
    from app.evaluation import sic_enrichment
    from app.evaluation.sic_scorer import SICGradingResult, SICItemGrade

    async def fake_grade(sic_key, turns, config=None):
        assert {i["chunk_id"] for i in sic_key["sic_catalog"]} == set(SPEC_ITEMS)
        return SICGradingResult(grades=[
            SICItemGrade(chunk_id="alex_teaser_t1_formal_path", elicited=True, earned_mode="earned",
                         evidence_quote="What would it take to move it forward?"),
            SICItemGrade(chunk_id="alex_teaser_t3_false_permanence", elicited=False, earned_mode="not_present",
                         omission_classification="appropriate_non_disclosure", evidence_quote=""),
        ])

    async def no_enrichment(*a, **k):
        raise AssertionError("teaser must not call enrichment")

    monkeypatch.setattr(scorer, "_grade", fake_grade)
    monkeypatch.setattr(sic_enrichment, "enrich_sic_results", no_enrichment)
    turns = [{"role": "user", "text": "What would it take to move it forward?"}, {"role": "assistant", "text": "Council approval."}]
    tiers = await scorer.evaluate(PERSONA, turns, scenario_id=SCENARIO)

    items = {i["chunk_id"]: i for t in tiers for i in t["items"]}
    assert set(items) == set(SPEC_ITEMS)
    assert items["alex_teaser_t1_formal_path"]["elicited"] and items["alex_teaser_t1_formal_path"]["credit_mode"] == "explicit"
    assert items["alex_teaser_t2_staff_time"]["opening_move"]["move"] == "Pick up a passing detail and ask about it"
    assert items["alex_teaser_t3_false_permanence"]["report_group"] == "outright"
    assert items["alex_teaser_t3_false_permanence"]["omission_classification"] == "appropriate_non_disclosure"
    assert all("consequence_text" not in t for t in tiers)
