"""Builds the messages sent to the router model.

The system prompt depends only on the disclosure map and its examples, so it
is identical for every turn of every session for that scenario. Keeping it
byte-stable lets OpenAI's automatic prompt caching reuse it, which matters for
latency. Everything that changes per turn goes in the user message.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Sequence

from .schema import NO_ITEM, MoveType, SessionState, Turn, load_map

PROMPTS_DIR = Path(__file__).parent / "prompts"
EXAMPLES_DIR = PROMPTS_DIR / "examples"

# How much recent conversation the router sees before the latest student turn.
CONTEXT_TURNS = 4
# Long turns are clipped so one rambling answer cannot blow up latency.
MAX_TURN_CHARS = 600


def _clip(text: str, limit: int = MAX_TURN_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _items_block(name: str) -> str:
    dmap = load_map(name)
    lines: List[str] = []
    for item in dmap.items:
        lines.append(f"- {item.chunk_id}: {item.label} (Tier {item.tier})")
        for cue in item.cues:
            lines.append(f"    · {cue}")
        for cue in item.not_a_cue:
            lines.append(f"    · NOT this topic's cue: {cue}")
    lines.append(f'- {NO_ITEM}: the turn touches none of the topics above')
    return "\n".join(lines)


def _planted_cues_block(name: str) -> str:
    dmap = load_map(name)
    if not dmap.planted_cues:
        return ""
    lines = ["Planted cues (things the persona mentions in passing that lead to a topic):"]
    for cue in dmap.planted_cues:
        lines.append(f'- "{cue.cue}" (said in the {cue.said_in.replace('_', ' ')}) leads to {cue.leads_to}')
    return "\n".join(lines)


@lru_cache(maxsize=None)
def load_examples(name: str) -> List[Dict]:
    """Few-shot examples for a map, validated against that map."""
    path = EXAMPLES_DIR / f"{name}.json"
    with path.open(encoding="utf-8") as f:
        examples = json.load(f)
    valid_items = set(load_map(name).chunk_ids) | {NO_ITEM}
    valid_moves = {m.value for m in MoveType}
    for i, ex in enumerate(examples):
        label = ex["label"]
        if label["move_type"] not in valid_moves:
            raise ValueError(f"{path.name} example {i}: unknown move_type {label['move_type']!r}")
        if label["target_item"] not in valid_items:
            raise ValueError(f"{path.name} example {i}: unknown target_item {label['target_item']!r}")
    return examples


def _examples_block(name: str) -> str:
    dmap = load_map(name)
    blocks: List[str] = []
    for ex in load_examples(name):
        parts = []
        if ex.get("persona_said"):
            parts.append(f'{dmap.persona_name} said: "{ex["persona_said"]}"')
        parts.append(f'Student: "{ex["student"]}"')
        label = {**ex["label"], "confidence": 0.9}
        parts.append("Label: " + json.dumps(label, ensure_ascii=False))
        blocks.append("\n".join(parts))
    return "\n\n".join(blocks)


@lru_cache(maxsize=None)
def build_system_prompt(name: str) -> str:
    dmap = load_map(name)
    template = (PROMPTS_DIR / "router_system.txt").read_text(encoding="utf-8")
    return template.format(
        persona_name=dmap.persona_name,
        pronouns=dmap.pronouns,
        assigned_goal=dmap.assigned_goal,
        items_block=_items_block(name),
        planted_cues_block=_planted_cues_block(name),
        examples_block=_examples_block(name),
    ).strip()


def build_user_message(name: str, turns: Sequence[Turn], state: SessionState) -> str:
    """Recent context + the latest student turn, which must be the last turn."""
    if not turns or turns[-1].role != "student":
        raise ValueError("the last turn must be the student's turn being labelled")
    dmap = load_map(name)

    latest = turns[-1]
    context = list(turns[:-1])[-CONTEXT_TURNS:]

    lines: List[str] = []
    if context:
        lines.append("Recent conversation:")
        for t in context:
            who = dmap.persona_name if t.role == "persona" else "Student"
            lines.append(f"{who}: {_clip(t.text)}")
    else:
        lines.append("Recent conversation: (none)")

    opened = [dmap.item(cid).label for cid in state.opened_items if dmap.item(cid)]
    lines.append("")
    lines.append(f"Topics already opened: {', '.join(opened) if opened else 'none'}")
    lines.append("")
    lines.append(f"LATEST STUDENT TURN (label this one): {_clip(latest.text)}")
    return "\n".join(lines)


def build_messages(name: str, turns: Sequence[Turn], state: SessionState) -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": build_system_prompt(name)},
        {"role": "user", "content": build_user_message(name, turns, state)},
    ]


# ---------------------------------------------------------------------------
# Decisions API (POST /v1/decisions)
# ---------------------------------------------------------------------------

# Short descriptions attached to each choice; the full definitions and
# examples are in the shared (cached) system prompt.
MOVE_DESCRIPTIONS: Dict[str, str] = {
    "general": "broad question about the goal, not aimed at one topic",
    "targeted": "direct question aimed at one specific topic",
    "follow_up": "digs into something the persona said in recent turns",
    "paraphrase": "restates a tension back in the student's own words",
    "interpretive": "asks how the persona thinks about something",
    "hypothetical": "poses an imagined situation",
    "blame": "attributes the delay to someone as a fault",
    "verdict": "asks for a yes/no judgement on the plan",
    "off_scenario": "outside the assigned goal",
    "small_talk": "greeting, thanks, logistics, no question",
    "unclear": "garbled or no recognizable question",
}

Q_MOVE = "move_type"
Q_ITEM = "target_item"
Q_CUE = "picked_up_cue"


def build_decision_questions(name: str) -> List[Dict]:
    """The three questions asked per turn: two choices and one predicate."""
    dmap = load_map(name)
    return [
        {
            "type": "choice",
            "name": Q_MOVE,
            "instructions": "Which move type is the LATEST STUDENT TURN? Apply the priority order in the rules.",
            "choices": [{"value": m.value, "description": MOVE_DESCRIPTIONS[m.value]} for m in MoveType],
        },
        {
            "type": "choice",
            "name": Q_ITEM,
            "instructions": "Which topic is the LATEST STUDENT TURN aimed at?",
            "choices": [{"value": i.chunk_id, "description": i.label} for i in dmap.items]
            + [{"value": NO_ITEM, "description": "none of the topics"}],
        },
        {
            "type": "predicate",
            "name": Q_CUE,
            "instructions": f"Does the LATEST STUDENT TURN refer back to something {dmap.persona_name} said earlier?",
        },
    ]


def build_decision_request(name: str, turns: Sequence[Turn], state: SessionState, model: str) -> Dict:
    dmap = load_map(name)
    return {
        "model": model,
        # Partitions cache reuse per scenario; the shared prefix is the system prompt.
        "prompt_cache_key": f"disclosure-router-{dmap.scenario_id}"[:64],
        "input": [
            {"role": "developer", "content": build_system_prompt(name)},
            {"role": "user", "content": build_user_message(name, turns, state)},
        ],
        "questions": build_decision_questions(name),
    }
