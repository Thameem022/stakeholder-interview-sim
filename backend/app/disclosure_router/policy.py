"""Turns the router's label into what the persona may say next.

This is where the disclosure rules live, in plain code, so they are the same
every run and can be tested without a model. The router model only labels the
student's turn; nothing it returns can open an item on its own:

- A general question opens only items whose map lists `general` in unlock_by
  (for the teaser, item 1 at general depth).
- Blame, verdict, off-scenario and small talk never open an item.
- Items that require interpretive moves (the teaser's Tier 3 signal) open only
  through those moves, or a follow-up once they are already open.
- No decision, low confidence, or an unknown item falls back to the safe
  default: general level only if that is what was asked, otherwise a brief
  reply; nothing new volunteered.

`decide` is pure: it returns the instruction and the next session state and
never mutates the state passed in.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from .schema import (
    DisclosureItem,
    DisclosureMap,
    Instruction,
    Length,
    MoveType,
    Openness,
    RouterDecision,
    SessionState,
    load_map,
)

# Below this, the label is treated as unreliable and the fallback is used.
CONFIDENCE_FLOOR = 0.6

# Moves that reach behind a stakeholder's first answer. On items that a
# targeted question can open, these open them too.
PROBING_MOVES = {
    MoveType.targeted,
    MoveType.follow_up,
    MoveType.paraphrase,
    MoveType.interpretive,
    MoveType.hypothetical,
}
# Moves that earn a longer answer (spec: "up to about 6 sentences after a
# strong follow-up, paraphrase or hypothetical").
STRONG_MOVES = {
    MoveType.follow_up,
    MoveType.paraphrase,
    MoveType.interpretive,
    MoveType.hypothetical,
}
# Moves that never open an item, whatever topic they touch.
CLOSED_MOVES = {
    MoveType.blame,
    MoveType.verdict,
    MoveType.off_scenario,
    MoveType.small_talk,
}

LENGTH_TEXT = {
    Length.short: "Keep it to 1-2 sentences.",
    Length.default: "Answer in 2-4 sentences.",
    Length.extended: "You may answer in up to 6 sentences.",
}


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def can_open(item: DisclosureItem, move: MoveType, state: SessionState) -> bool:
    """Whether `move` is allowed to open `item` at targeted depth this turn."""
    if move in CLOSED_MOVES or move is MoveType.unclear:
        return False
    already_open = item.chunk_id in state.opened_items
    if move is MoveType.follow_up:
        # Following up on something already open keeps that thread going.
        if already_open:
            return True
        if item.follow_up_requires_open:
            return False
    if move in item.unlock_by:
        return True
    # A stronger probing move opens anything a plain targeted question opens.
    return move in PROBING_MOVES and MoveType.targeted in item.unlock_by


def _general_items(dmap: DisclosureMap) -> List[DisclosureItem]:
    return [i for i in dmap.items if MoveType.general in i.unlock_by]


def _do_not_mention(dmap: DisclosureMap, state: SessionState, allowed: Optional[str]) -> List[str]:
    """Labels of items the persona must not volunteer this turn.

    That is every item not opened yet, except the one allowed this turn and
    items a general question may already touch.
    """
    return [
        i.label
        for i in dmap.items
        if i.chunk_id not in state.opened_items
        and i.chunk_id != allowed
        and MoveType.general not in i.unlock_by
    ]


def _guard_line(dmap: DisclosureMap, state: SessionState, allowed: Optional[str]) -> str:
    hidden = _do_not_mention(dmap, state, allowed)
    if not hidden:
        return ""
    return " Do not bring up: " + "; ".join(hidden) + "."


# ---------------------------------------------------------------------------
# Instruction builders
# ---------------------------------------------------------------------------


def _general_instruction(
    dmap: DisclosureMap, state: SessionState, *, asked: bool, fallback: bool, reason: str
) -> Tuple[Instruction, Optional[str]]:
    """The general (Tier 1) account.

    `asked` is True only when the router labelled the turn a general question.
    Otherwise (router failed, unsure, no known topic, or a move that cannot
    open its target) we don't know what the student said, so the guidance is
    conditional: give the general account only if that is what they asked,
    and otherwise reply briefly. Handing the persona the content
    unconditionally made it recite the answer to a plain "Hey Alex".
    """
    items = _general_items(dmap)
    item = items[0] if items else None
    content = item.general_answer if item and item.general_answer else "the general situation"
    guard = _guard_line(dmap, state, item.chunk_id if item else None)
    if asked:
        text = f"{LENGTH_TEXT[Length.default]} Stay at the general level: {content}{guard}"
    else:
        text = (
            f"{LENGTH_TEXT[Length.default]} Respond only to what the student actually said. "
            f"If they asked why the plan has not moved forward, stay at the general level: {content} "
            f"If they did not ask that (a greeting, thanks, or something else), reply briefly and "
            f"naturally and invite their question; do not volunteer the reasons.{guard}"
        )
    return (
        Instruction(
            openness=Openness.tier1,
            length=Length.default,
            item=item.chunk_id if item else None,
            text=text,
            fallback=fallback,
            reason=reason,
        ),
        # Only a real general question counts as opening the item.
        item.chunk_id if item and asked else None,
    )


def _closed_instruction(dmap: DisclosureMap, state: SessionState, move: MoveType) -> Instruction:
    guard = _guard_line(dmap, state, None)
    if move is MoveType.blame:
        body = (
            "The student framed the delay as someone's fault. Give a shorter, procedural answer "
            "about how decisions like this get made. Do not blame the council, staff or any department."
        )
        reason = "blame: procedural retreat"
    elif move is MoveType.verdict:
        body = (
            "The student asked for a verdict. Politely decline to say whether the plan should be "
            "built or will work, and do not predict whether or when it will happen."
        )
        reason = "verdict: decline to commit"
    elif move is MoveType.off_scenario:
        body = "Give a brief in-character answer, then gently bring the conversation back to the 2018 study."
        reason = "off-scenario: brief answer and return"
    else:
        body = "Respond briefly and naturally, and invite their question."
        reason = "small talk"
    return Instruction(
        openness=Openness.procedural,
        length=Length.short,
        item=None,
        text=f"{LENGTH_TEXT[Length.short]} {body}{guard}",
        fallback=False,
        reason=reason,
    )


def _open_instruction(
    dmap: DisclosureMap, state: SessionState, item: DisclosureItem, decision: RouterDecision
) -> Instruction:
    strong = decision.move_type in STRONG_MOVES or decision.picked_up_cue
    length = Length.extended if strong else Length.default
    guard = _guard_line(dmap, state, item.chunk_id)

    if item.disclosure_mode == "indirect":
        restraint = f" {item.allowed_restraint}" if item.allowed_restraint else ""
        text = (
            f"{LENGTH_TEXT[length]} The student's framing has made room for this, but acknowledge it "
            f"only indirectly, in your own reflective words, never as a flat statement: "
            f"{item.targeted_answer}{restraint}{guard}"
        )
        openness = Openness.indirect
    else:
        text = f"{LENGTH_TEXT[length]} You may now share: {item.targeted_answer}{guard}"
        openness = Openness.targeted

    return Instruction(
        openness=openness,
        length=length,
        item=item.chunk_id,
        text=text,
        fallback=False,
        reason=f"{decision.move_type.value} opens {item.chunk_id}",
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _next_state(state: SessionState, opened: Optional[str], focus: Optional[str]) -> SessionState:
    opened_items = list(state.opened_items)
    if opened and opened not in opened_items:
        opened_items.append(opened)
    # model_copy keeps fields the policy does not own (e.g. opener_id).
    return state.model_copy(
        update={
            "turn": state.turn + 1,
            "opened_items": opened_items,
            "last_item": focus if focus is not None else state.last_item,
        }
    )


def decide(
    name: str, decision: Optional[RouterDecision], state: SessionState
) -> Tuple[Instruction, SessionState]:
    """Instruction for the persona's next reply, and the updated session state."""
    dmap = load_map(name)

    # 1. Router failed, unsure, or the turn is unreadable: safe default.
    if decision is None:
        instr, opened = _general_instruction(dmap, state, asked=False, fallback=True, reason="router unavailable")
        return instr, _next_state(state, opened, None)
    if decision.move_type is MoveType.unclear or decision.confidence < CONFIDENCE_FLOOR:
        why = "unclear turn" if decision.move_type is MoveType.unclear else f"low confidence {decision.confidence:.2f}"
        instr, opened = _general_instruction(dmap, state, asked=False, fallback=True, reason=why)
        return instr, _next_state(state, opened, None)

    move = decision.move_type

    # 2. Moves that never open anything.
    if move in CLOSED_MOVES:
        return _closed_instruction(dmap, state, move), _next_state(state, None, None)

    # 3. Broad goal question: the general account only.
    if move is MoveType.general:
        instr, opened = _general_instruction(dmap, state, asked=True, fallback=False, reason="general: Tier 1 only")
        return instr, _next_state(state, opened, opened)

    # 4. Probing moves. Resolve the target; a follow-up with no topic follows the last one.
    item_id = decision.item_id
    if item_id is None and move is MoveType.follow_up:
        item_id = state.last_item
    item = dmap.item(item_id) if item_id else None

    if item is None:
        instr, opened = _general_instruction(
            dmap, state, asked=False, fallback=item_id is not None, reason=f"{move.value} with no known topic"
        )
        return instr, _next_state(state, opened, None)

    if not can_open(item, move, state):
        instr, opened = _general_instruction(
            dmap, state, asked=False, fallback=False, reason=f"{move.value} cannot open {item.chunk_id}"
        )
        return instr, _next_state(state, opened, None)

    return _open_instruction(dmap, state, item, decision), _next_state(state, item.chunk_id, item.chunk_id)
