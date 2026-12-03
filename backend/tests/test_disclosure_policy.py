"""Disclosure router policy: the rules that decide what Alex may say. No API calls."""

from __future__ import annotations

import itertools

import pytest

from app.disclosure_router.policy import CONFIDENCE_FLOOR, decide
from app.disclosure_router.schema import (
    Length,
    MoveType,
    Openness,
    SessionState,
    decision_model_for,
    load_map,
)

NAME = "alex_teaser"
T1 = "alex_teaser_t1_formal_path"
T2_STAFF = "alex_teaser_t2_staff_time"
T2_APPROVAL = "alex_teaser_t2_approval_appetite"
T3 = "alex_teaser_t3_false_permanence"
ALL_ITEMS = [T1, T2_STAFF, T2_APPROVAL, T3, "none"]
Decision = decision_model_for(load_map(NAME))


def d(move: str, item: str = "none", *, cue: bool = False, conf: float = 0.9):
    return Decision.model_validate(
        {
            "move_type": move,
            "target_item": item,
            "picked_up_cue": cue,
            "confidence": conf,
            "rationale": "test",
        }
    )


def opened(*items: str) -> SessionState:
    return SessionState(opened_items=list(items), last_item=items[-1] if items else None)


# ---------------------------------------------------------------------------
# Hard caps: checked across every move x item x state combination
# ---------------------------------------------------------------------------

STATES = [SessionState(), opened(T1), opened(T1, T2_STAFF), opened(T1, T3)]
COMBOS = list(itertools.product(MoveType, ALL_ITEMS, [False, True], STATES))


@pytest.mark.parametrize("move,item,cue,state", COMBOS)
def test_hard_caps(move, item, cue, state):
    instr, new_state = decide(NAME, d(move.value, item, cue=cue), state)
    newly_opened = set(new_state.opened_items) - set(state.opened_items)

    # A general question never opens items 2-4.
    if move is MoveType.general:
        assert newly_opened <= {T1}
        assert instr.item in (T1, None)

    # Blame, verdict, off-scenario and small talk never open anything.
    if move in {MoveType.blame, MoveType.verdict, MoveType.off_scenario, MoveType.small_talk}:
        assert instr.item is None
        assert not newly_opened
        assert instr.length is Length.short

    # Tier 3 opens only by paraphrase / interpretive / hypothetical,
    # or a follow-up once it is already open.
    if instr.item == T3:
        assert move in {MoveType.paraphrase, MoveType.interpretive, MoveType.hypothetical} or (
            move is MoveType.follow_up and T3 in state.opened_items
        )
        assert instr.openness is Openness.indirect

    # Default answers stay short enough for a five-minute interview.
    assert instr.length in (Length.short, Length.default, Length.extended)
    # State only grows, and the input state is never mutated.
    assert set(state.opened_items) <= set(new_state.opened_items)
    assert new_state.turn == state.turn + 1


def test_input_state_not_mutated():
    state = SessionState()
    decide(NAME, d("targeted", T2_STAFF), state)
    assert state.opened_items == [] and state.turn == 0


# ---------------------------------------------------------------------------
# Spec forks and expected behavior
# ---------------------------------------------------------------------------


def test_general_goal_question_gets_tier1_only():
    instr, state = decide(NAME, d("general", T1), SessionState())
    assert instr.openness is Openness.tier1
    assert instr.length is Length.default
    assert "council approval" in instr.text
    for hidden in ("Staff time", "What can win approval", "What a wall would promise"):
        assert hidden in instr.text  # listed under "Do not bring up"
    assert state.opened_items == [T1]


def test_general_question_aimed_at_tier2_still_tier1():
    instr, state = decide(NAME, d("general", T2_STAFF), SessionState())
    assert instr.item == T1
    assert T2_STAFF not in state.opened_items


def test_targeted_staff_question_opens_item_2():
    instr, state = decide(NAME, d("targeted", T2_STAFF), opened(T1))
    assert instr.item == T2_STAFF
    assert instr.openness is Openness.targeted
    assert instr.length is Length.default
    assert "same people doing both" in instr.text
    assert "Staff time" not in instr.text.split("Do not bring up:")[-1]
    assert T2_STAFF in state.opened_items


def test_picking_up_public_works_cue_earns_longer_answer():
    instr, _ = decide(NAME, d("follow_up", T2_STAFF, cue=True), opened(T1))
    assert instr.item == T2_STAFF
    assert instr.length is Length.extended


def test_blame_gets_procedural_retreat():
    instr, state = decide(NAME, d("blame", T2_APPROVAL), opened(T1))
    assert instr.openness is Openness.procedural
    assert "Do not blame" in instr.text
    assert T2_APPROVAL not in state.opened_items


def test_verdict_declines_and_never_opens_tier3():
    instr, state = decide(NAME, d("verdict", T3), opened(T1, T2_APPROVAL))
    assert instr.item is None
    assert "decline" in instr.text
    assert T3 not in state.opened_items


def test_targeted_question_cannot_open_tier3():
    instr, state = decide(NAME, d("targeted", T3), opened(T1))
    assert instr.item == T1  # stays general
    assert T3 not in state.opened_items
    assert "What a wall would promise" in instr.text


def test_paraphrase_opens_tier3_indirectly_and_allows_restraint():
    instr, state = decide(NAME, d("paraphrase", T3, cue=True), opened(T1, T2_APPROVAL))
    assert instr.item == T3
    assert instr.openness is Openness.indirect
    assert instr.length is Length.extended
    assert "indirectly" in instr.text
    assert "decline" in instr.text  # allowed restraint carried through
    assert T3 in state.opened_items


def test_follow_up_on_tier3_needs_it_open_first():
    instr, _ = decide(NAME, d("follow_up", T3), opened(T1))
    assert instr.item != T3
    instr, _ = decide(NAME, d("follow_up", T3), opened(T1, T3))
    assert instr.item == T3


def test_follow_up_without_topic_follows_last_item():
    instr, _ = decide(NAME, d("follow_up", "none"), opened(T1, T2_STAFF))
    assert instr.item == T2_STAFF


def test_hypothetical_on_tier2_opens_it():
    instr, _ = decide(NAME, d("hypothetical", T2_APPROVAL), opened(T1))
    assert instr.item == T2_APPROVAL
    assert instr.length is Length.extended


def test_opened_items_are_not_hidden_later():
    instr, _ = decide(NAME, d("general", T1), opened(T1, T2_STAFF))
    assert "Staff time" not in instr.text


# ---------------------------------------------------------------------------
# Fallbacks
# ---------------------------------------------------------------------------


def test_no_decision_falls_back_safely():
    instr, state = decide(NAME, None, SessionState())
    assert instr.fallback
    assert instr.openness is Openness.tier1
    assert instr.length is Length.default
    assert state.turn == 1


def test_low_confidence_falls_back_even_for_tier3():
    instr, state = decide(NAME, d("paraphrase", T3, conf=CONFIDENCE_FLOOR - 0.01), opened(T1))
    assert instr.fallback
    assert instr.item == T1
    assert T3 not in state.opened_items


def test_confidence_at_floor_is_trusted():
    instr, _ = decide(NAME, d("targeted", T2_STAFF, conf=CONFIDENCE_FLOOR), opened(T1))
    assert not instr.fallback
    assert instr.item == T2_STAFF


def test_unclear_falls_back():
    instr, _ = decide(NAME, d("unclear", T2_STAFF), SessionState())
    assert instr.fallback
    assert instr.item == T1


def test_instruction_text_stays_short():
    # Injected before every reply; long instructions cost latency and attention.
    for move, item in itertools.product(MoveType, ALL_ITEMS):
        instr, _ = decide(NAME, d(move.value, item), SessionState())
        assert len(instr.text.split()) < 120, (move, item, instr.text)


# --- Fallback must not recite the general answer to a turn nobody asked -------
# Regression: with the router timed out on "Hey Alex", the fallback said
# "Stay at the general level: it needs council approval..." and Alex recited it.


def _fallback_cases():
    from app.disclosure_router.schema import decision_model_for, load_map as _lm

    D = decision_model_for(_lm("alex_teaser"))
    return [
        ("router unavailable", None),
        ("unclear", D(move_type="unclear", target_item="none", picked_up_cue=False, confidence=0.9, rationale="")),
        ("low confidence", D(move_type="general", target_item="none", picked_up_cue=False, confidence=0.3, rationale="")),
        ("no known topic", D(move_type="targeted", target_item="none", picked_up_cue=False, confidence=0.9, rationale="")),
    ]


@pytest.mark.parametrize("label,decision", _fallback_cases(), ids=[c[0] for c in _fallback_cases()])
def test_uncertain_turns_get_conditional_guidance_and_open_nothing(label, decision):
    from app.disclosure_router.policy import decide as _decide
    from app.disclosure_router.schema import SessionState as _S

    instr, state = _decide("alex_teaser", decision, _S())
    assert "Respond only to what the student actually said" in instr.text
    assert "do not volunteer the reasons" in instr.text
    assert "Stay at the general level:" not in instr.text
    assert state.opened_items == []


def test_a_real_general_question_still_gets_the_general_account():
    from app.disclosure_router.policy import decide as _decide
    from app.disclosure_router.schema import SessionState as _S, decision_model_for, load_map as _lm

    D = decision_model_for(_lm("alex_teaser"))
    d = D(move_type="general", target_item="alex_teaser_t1_formal_path", picked_up_cue=False, confidence=0.95, rationale="")
    instr, state = _decide("alex_teaser", d, _S())
    assert "Stay at the general level: it needs council approval" in instr.text
    assert state.opened_items == ["alex_teaser_t1_formal_path"]
