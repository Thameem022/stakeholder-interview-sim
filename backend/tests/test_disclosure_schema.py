"""Disclosure router contracts: map loading and the model-facing schema. No API calls."""

from __future__ import annotations

import copy
import json

import pytest
from openai.lib._pydantic import to_strict_json_schema
from pydantic import ValidationError

from app.disclosure_router.schema import (
    MAPS_DIR,
    DisclosureMap,
    MoveType,
    decision_model_for,
    load_map,
)

TEASER_IDS = [
    "alex_teaser_t1_formal_path",
    "alex_teaser_t2_staff_time",
    "alex_teaser_t2_approval_appetite",
    "alex_teaser_t3_false_permanence",
]


@pytest.fixture
def raw_map() -> dict:
    with (MAPS_DIR / "alex_teaser.json").open(encoding="utf-8") as f:
        return json.load(f)


def test_teaser_map_loads_with_spec_items():
    dmap = load_map("alex_teaser")
    assert dmap.scenario_id == "teaser_study_that_stalled"
    assert dmap.chunk_ids == TEASER_IDS
    assert [i.tier for i in dmap.items] == [1, 2, 2, 3]


def test_only_item_1_opens_to_a_general_question():
    dmap = load_map("alex_teaser")
    opens_on_general = [i.chunk_id for i in dmap.items if MoveType.general in i.unlock_by]
    assert opens_on_general == ["alex_teaser_t1_formal_path"]


def test_tier3_opens_only_by_interpretive_moves():
    item = load_map("alex_teaser").item("alex_teaser_t3_false_permanence")
    assert set(item.unlock_by) == {MoveType.paraphrase, MoveType.interpretive, MoveType.hypothetical}
    assert item.follow_up_requires_open
    assert item.disclosure_mode == "indirect"


def test_teaser_ids_match_the_sic_key_in_the_spec():
    # Router logs and SIC grades are joined on chunk_id; the teaser key uses these four.
    assert sorted(load_map("alex_teaser").chunk_ids) == sorted(TEASER_IDS)


def test_map_rejects_unknown_fields(raw_map):
    raw_map["items"][0]["surprise"] = True
    with pytest.raises(ValidationError):
        DisclosureMap.model_validate(raw_map)


def test_map_rejects_duplicate_chunk_ids(raw_map):
    raw_map["items"].append(copy.deepcopy(raw_map["items"][0]))
    with pytest.raises(ValidationError):
        DisclosureMap.model_validate(raw_map)


def test_map_rejects_cue_pointing_at_unknown_item(raw_map):
    raw_map["planted_cues"][0]["leads_to"] = "does_not_exist"
    with pytest.raises(ValidationError):
        DisclosureMap.model_validate(raw_map)


def test_map_rejects_unknown_move_type(raw_map):
    raw_map["items"][0]["unlock_by"] = ["shouting"]
    with pytest.raises(ValidationError):
        DisclosureMap.model_validate(raw_map)


def test_decision_target_item_limited_to_map_ids():
    Decision = decision_model_for(load_map("alex_teaser"))
    ok = Decision.model_validate(
        {
            "move_type": "targeted",
            "target_item": "alex_teaser_t2_staff_time",
            "picked_up_cue": True,
            "confidence": 0.9,
            "rationale": "Asked about the Public Works meeting.",
        }
    )
    assert ok.item_id == "alex_teaser_t2_staff_time"

    with pytest.raises(ValidationError):
        Decision.model_validate({**ok.model_dump(mode="json"), "target_item": "made_up_item"})


def test_decision_none_item_and_confidence_clamp():
    Decision = decision_model_for(load_map("alex_teaser"))
    d = Decision.model_validate(
        {
            "move_type": "blame",
            "target_item": "none",
            "picked_up_cue": False,
            "confidence": 1.7,
            "rationale": "Blame framing.",
        }
    )
    assert d.item_id is None
    assert d.confidence == 1.0


def test_decision_schema_is_openai_strict_compatible():
    schema = to_strict_json_schema(decision_model_for(load_map("alex_teaser")))
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {
        "move_type",
        "target_item",
        "picked_up_cue",
        "confidence",
        "rationale",
    }
    dumped = json.dumps(schema)
    for cid in TEASER_IDS + ["none"]:
        assert cid in dumped
