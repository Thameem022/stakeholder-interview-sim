"""Teaser persona config and the guidance text Alex receives. No API calls."""

from __future__ import annotations

import json
import random

import pytest
from pydantic import ValidationError

from app.disclosure_router.persona import (
    GUIDANCE_PREFIX,
    PERSONAS_DIR,
    TeaserPersona,
    build_instructions,
    choose_opener,
    load_persona,
    opener_guidance,
    should_wrap_up,
    teaser_block,
    turn_guidance,
)
from app.disclosure_router.policy import decide
from app.disclosure_router.schema import SessionState, decision_model_for, load_map

NAME = "alex_teaser"


@pytest.fixture
def raw() -> dict:
    with (PERSONAS_DIR / f"{NAME}.json").open(encoding="utf-8") as f:
        return json.load(f)


def test_persona_loads_and_matches_map():
    p = load_persona(NAME)
    assert p.persona_id == "alex_martinez"
    assert p.scenario_id == load_map(p.disclosure_map).scenario_id
    assert p.timing.interview_seconds == 300
    assert p.timing.wrap_up_at_seconds == 270


def test_every_opener_has_the_planted_public_works_cue():
    p = load_persona(NAME)
    assert len(p.openers) >= 2
    cue = load_map(NAME).planted_cues[0]
    assert cue.said_in == "opener" and "Public Works" in cue.cue
    for o in p.openers:
        assert cue.cue.lower() in o.text.lower(), o.id
        assert "five minutes" in o.text, o.id


def test_spec_opener_is_kept_verbatim():
    assert load_persona(NAME).opener("spec").text == (
        "Hi, come on in. I've got about five minutes before I head over to a flooding coordination "
        "meeting with Public Works, so let's make good use of it. What would you like to know?"
    )


def test_opener_without_planted_cue_rejected(raw):
    raw["openers"].append({"id": "no_cue", "text": "Hi, what would you like to know?"})
    with pytest.raises(ValidationError):
        TeaserPersona.model_validate(raw)


def test_duplicate_opener_ids_rejected(raw):
    raw["openers"].append(dict(raw["openers"][0]))
    with pytest.raises(ValidationError):
        TeaserPersona.model_validate(raw)


def test_choose_opener_records_it_in_state():
    opener, state = choose_opener(NAME, SessionState(), rng=random.Random(1))
    assert state.opener_id == opener.id
    assert opener in load_persona(NAME).openers


def test_choose_opener_is_sticky_for_the_session():
    _, state = choose_opener(NAME, SessionState(), opener_id="warm")
    again, same = choose_opener(NAME, state, opener_id="busy_day")
    assert again.id == "warm" and same.opener_id == "warm"


def test_choose_opener_uses_every_variant():
    seen = {choose_opener(NAME, SessionState(), rng=random.Random(i))[0].id for i in range(200)}
    assert seen == {o.id for o in load_persona(NAME).openers}


def test_choose_unknown_opener_raises():
    with pytest.raises(KeyError):
        choose_opener(NAME, SessionState(), opener_id="nope")


def test_policy_keeps_opener_id_across_turns():
    _, state = choose_opener(NAME, SessionState(), opener_id="apologetic")
    for _ in range(3):
        _, state = decide(NAME, None, state)
    assert state.opener_id == "apologetic" and state.turn == 3


def test_teaser_block_has_canon_and_guardrails():
    block = teaser_block(NAME)
    for must in (
        "Downtown Waterfront Resilience Feasibility Study (2018)",
        "until about 2050",
        "excluded residential neighborhoods",
        "backflow preventers",
        "council approval",
        "Dollar figures",
        "Do not blame",
        "TURN GUIDANCE",
        "she/her",
        "NOT too broad",
    ):
        assert must in block, must


def test_teaser_block_never_contains_items_2_to_4():
    # Their content only reaches Alex through turn guidance, when the policy allows it.
    block = teaser_block(NAME).lower()
    for item in load_map(NAME).items:
        if item.tier == 1:
            continue
        assert item.targeted_answer.lower()[:40] not in block, item.chunk_id
    for phrase in ("same people doing both", "incremental and reversible", "permanence nobody can promise"):
        assert phrase not in block


def test_instructions_are_base_prompt_then_teaser_block_last():
    full = build_instructions(NAME)
    assert "Alex Martinez" in full
    assert full.rstrip().endswith(teaser_block(NAME).rstrip())
    # The base prompt's "ask to narrow broad questions" rule comes before the override.
    assert full.index("overly broad") < full.index("NOT too broad")


def test_opener_guidance_quotes_the_sessions_opener():
    _, state = choose_opener(NAME, SessionState(), opener_id="busy_day")
    g = opener_guidance(NAME, state)
    assert g.startswith(GUIDANCE_PREFIX)
    assert load_persona(NAME).opener("busy_day").text in g


def test_opener_guidance_requires_a_chosen_opener():
    with pytest.raises(ValueError):
        opener_guidance(NAME, SessionState())


def test_turn_guidance_wraps_policy_instruction():
    instr, _ = decide(NAME, None, SessionState())
    g = turn_guidance(NAME, instr)
    assert g.startswith(GUIDANCE_PREFIX)
    assert instr.text in g
    assert "head out" not in g


def test_turn_guidance_adds_wrap_up_after_4_30():
    instr, _ = decide(NAME, None, SessionState())
    g = turn_guidance(NAME, instr, wrap_up=should_wrap_up(NAME, 271))
    assert "head out in a minute" in g
    assert not should_wrap_up(NAME, 269)


def test_wrap_up_must_precede_end(raw):
    raw["timing"]["wrap_up_at_seconds"] = 300
    with pytest.raises(ValidationError):
        TeaserPersona.model_validate(raw)


def test_persona_must_match_its_map(raw):
    raw["scenario_id"] = "some_other_scenario"
    with pytest.raises(ValidationError):
        TeaserPersona.model_validate(raw)


def test_missing_instructions_file_rejected(raw):
    raw["instructions_file"] = "nope.txt"
    with pytest.raises(ValidationError):
        TeaserPersona.model_validate(raw)


def test_guidance_never_reveals_tier3_for_a_verdict():
    Decision = decision_model_for(load_map(NAME))
    d = Decision(move_type="verdict", target_item="alex_teaser_t3_false_permanence",
                 picked_up_cue=False, confidence=0.95, rationale="")
    instr, _ = decide(NAME, d, SessionState())
    assert "permanence nobody can promise" not in turn_guidance(NAME, instr)



# --- Default opener: the spec's line, 10 of 10 runs -------------------------


def test_sessions_open_with_the_spec_line_by_default(monkeypatch):
    monkeypatch.delenv("DISCLOSURE_ROUTER_OPENER", raising=False)
    spec = load_persona(NAME).opener("spec")
    for _ in range(10):
        opener, state = choose_opener(NAME, SessionState())
        assert opener == spec and state.opener_id == "spec"
    assert load_persona(NAME).default_opener == "spec"


def test_opener_env_rotates_or_forces(monkeypatch):
    monkeypatch.setenv("DISCLOSURE_ROUTER_OPENER", "random")
    seen = {choose_opener(NAME, SessionState())[0].id for _ in range(200)}
    assert seen == {o.id for o in load_persona(NAME).openers}
    monkeypatch.setenv("DISCLOSURE_ROUTER_OPENER", "warm")
    assert choose_opener(NAME, SessionState())[0].id == "warm"
    monkeypatch.setenv("DISCLOSURE_ROUTER_OPENER", "nope")
    with pytest.raises(KeyError):
        choose_opener(NAME, SessionState())


def test_default_opener_must_exist(raw):
    raw["default_opener"] = "missing"
    with pytest.raises(ValidationError):
        TeaserPersona.model_validate(raw)
