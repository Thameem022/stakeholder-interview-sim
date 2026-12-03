"""Text harness helpers and the scripted-transcript file. No API calls."""

from __future__ import annotations

from app.disclosure_router.harness import (
    invented_facts,
    load_scripts,
    possible_leaks,
    sentences,
)
from app.disclosure_router.persona import load_persona
from app.disclosure_router.schema import load_map

STAFF = "alex_teaser_t2_staff_time"


def test_sentence_count():
    assert sentences("Yes. It needs council approval! Does that help?") == 3
    assert sentences("One sentence without end") == 1
    assert sentences("") == 0


def test_leak_flagged_only_when_item_closed_and_not_allowed():
    reply = "Honestly, it's the same people doing both."
    assert possible_leaks(reply, opened=[], allowed=None) == [STAFF]
    assert possible_leaks(reply, opened=[STAFF], allowed=None) == []
    assert possible_leaks(reply, opened=[], allowed=STAFF) == []


def test_invented_facts():
    assert invented_facts("It would cost $40 million.")
    assert invented_facts("Council voted it down.")
    assert invented_facts("We met in 2021.")
    assert not invented_facts("The 2018 study looked out to about 2050.")
    assert not invented_facts("The cost was high, but in line with similar towns.")


def test_scripts_cover_the_spec_seven_and_are_valid():
    scripts = load_scripts()
    assert [s["id"][0] for s in scripts] == list("1234567")
    item_ids = set(load_map("alex_teaser").chunk_ids)
    opener_ids = {o.id for o in load_persona("alex_teaser").openers}
    for s in scripts:
        assert s["student"], s["id"]
        assert s.get("opener_id") in opener_ids, s["id"]
        exp = s["expect"]
        for key in ("opened_exactly", "opened_includes", "not_opened"):
            assert set(exp.get(key, [])) <= item_ids, (s["id"], key)
    too_short = next(s for s in scripts if s["id"] == "7_too_short")
    assert len(too_short["student"]) < 3
