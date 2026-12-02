"""Disclosure router prompt building. No API calls."""

from __future__ import annotations

import re

import pytest

from app.disclosure_router.prompt import (
    CONTEXT_TURNS,
    build_messages,
    build_system_prompt,
    build_user_message,
    load_examples,
)
from app.disclosure_router.schema import MoveType, SessionState, Turn, load_map

NAME = "alex_teaser"


def test_system_prompt_has_no_unfilled_placeholders():
    prompt = build_system_prompt(NAME)
    assert not re.search(r"\{[a-z_]+\}", prompt)


def test_system_prompt_lists_every_item_and_move():
    prompt = build_system_prompt(NAME)
    for cid in load_map(NAME).chunk_ids:
        assert cid in prompt
    for move in MoveType:
        assert f"- {move.value}:" in prompt
    assert "Public Works" in prompt  # planted cue is described


def test_system_prompt_is_stable_for_caching():
    build_system_prompt.cache_clear()
    first = build_system_prompt(NAME)
    build_system_prompt.cache_clear()
    assert build_system_prompt(NAME) == first


def test_examples_cover_every_item_and_key_moves():
    examples = load_examples(NAME)
    items = {e["label"]["target_item"] for e in examples}
    moves = {e["label"]["move_type"] for e in examples}
    assert set(load_map(NAME).chunk_ids) <= items
    # The spec's forks must each have an example.
    assert {"general", "targeted", "follow_up", "paraphrase", "blame", "verdict"} <= moves


def test_user_message_labels_only_latest_turn_and_clips_context():
    turns = [Turn(role="persona", text="Hi, come on in.")]
    for i in range(6):
        turns.append(Turn(role="student", text=f"question {i}"))
        turns.append(Turn(role="persona", text=f"answer {i}"))
    turns.append(Turn(role="student", text="You mentioned Public Works?"))

    msg = build_user_message(NAME, turns, SessionState())
    assert msg.endswith("LATEST STUDENT TURN (label this one): You mentioned Public Works?")
    context_lines = [l for l in msg.splitlines() if l.startswith(("Student:", "Alex Martinez:"))]
    assert len(context_lines) == CONTEXT_TURNS
    assert "question 0" not in msg
    assert "Topics already opened: none" in msg


def test_user_message_shows_opened_topics_by_label():
    state = SessionState(opened_items=["alex_teaser_t1_formal_path"])
    msg = build_user_message(NAME, [Turn(role="student", text="And then?")], state)
    assert "Topics already opened: The formal path" in msg
    assert "Recent conversation: (none)" in msg


def test_user_message_clips_long_turns():
    msg = build_user_message(NAME, [Turn(role="student", text="word " * 1000)], SessionState())
    assert len(msg) < 900


def test_user_message_requires_student_last():
    with pytest.raises(ValueError):
        build_user_message(NAME, [Turn(role="persona", text="Hello")], SessionState())


def test_build_messages_shape():
    msgs = build_messages(NAME, [Turn(role="student", text="Why hasn't it been built?")], SessionState())
    assert [m["role"] for m in msgs] == ["system", "user"]
