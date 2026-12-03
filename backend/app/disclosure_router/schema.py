"""Contracts for the disclosure router.

Three groups of models live here:

1. DisclosureMap / DisclosureItem: validate a persona's map file
   (maps/<name>.json) at load time, so a bad map fails at startup rather than
   mid-interview.
2. RouterDecision: what the small model must return. It only *labels* the
   student's turn (move type, target item, confidence). It never chooses how
   much Alex reveals or how long she talks; policy.py does that in plain code.
   The class sent to OpenAI is built per map by `decision_model_for`, so
   `target_item` is an enum of that map's chunk_ids and the model cannot
   invent an item.
3. Instruction / SessionState: what policy.py produces and tracks.
"""

from __future__ import annotations

import json
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import List, Literal, Optional, Type

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator, model_validator

MAPS_DIR = Path(__file__).parent / "maps"

NO_ITEM = "none"


# ---------------------------------------------------------------------------
# Labels the small model chooses from
# ---------------------------------------------------------------------------


class MoveType(str, Enum):
    """What kind of turn the student just took."""

    general = "general"            # broad goal question: "Why hasn't it been built?"
    targeted = "targeted"          # aimed at one specific topic: staffing, approval politics
    follow_up = "follow_up"        # digs into something Alex just said
    paraphrase = "paraphrase"      # restates a tension back to Alex
    interpretive = "interpretive"  # "how do you think about..." rather than "will it work"
    hypothetical = "hypothetical"  # "if a wall were built, what would it signal?"
    blame = "blame"                # "Is the council blocking it?"
    verdict = "verdict"            # "Should they build it?" / "Would it work?"
    off_scenario = "off_scenario"  # retreat, buyouts, thresholds, residential gap...
    small_talk = "small_talk"      # greetings, introductions, thanks, logistics
    unclear = "unclear"            # garbled transcript or no real question


class Openness(str, Enum):
    """How much the persona may reveal this turn (chosen by policy, not the model)."""

    procedural = "procedural"  # process facts only, no item content
    tier1 = "tier1"            # general account (item 1 at general depth)
    targeted = "targeted"      # one item at targeted depth
    indirect = "indirect"      # Tier 3 signal, acknowledged indirectly only


class Length(str, Enum):
    short = "short"        # 1-2 sentences
    default = "default"    # 2-4 sentences
    extended = "extended"  # up to ~6 sentences, after a strong move


# ---------------------------------------------------------------------------
# Disclosure map (data file) models
# ---------------------------------------------------------------------------


class PlantedCue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue: str
    said_in: str
    leads_to: str


class DisclosureItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    label: str
    tier: Literal[1, 2, 3]
    type: Literal["fact", "signal"]
    unlock_by: List[MoveType] = Field(min_length=1)
    general_answer: Optional[str]
    targeted_answer: str
    cues: List[str] = Field(min_length=1)
    # Tier 3 options
    follow_up_requires_open: bool = False
    disclosure_mode: Literal["direct", "indirect"] = "direct"
    allowed_restraint: Optional[str] = None
    not_a_cue: List[str] = Field(default_factory=list)

    @field_validator("chunk_id")
    @classmethod
    def _chunk_id_not_reserved(cls, v: str) -> str:
        if v == NO_ITEM:
            raise ValueError(f"chunk_id may not be the reserved value {NO_ITEM!r}")
        return v


class DisclosureMap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    about: Optional[str] = Field(default=None, alias="_about")
    version: str
    persona_id: str
    persona_name: str
    pronouns: str
    scenario_id: str
    assigned_goal: str
    planted_cues: List[PlantedCue] = Field(default_factory=list)
    items: List[DisclosureItem] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_consistency(self) -> "DisclosureMap":
        ids = [i.chunk_id for i in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate chunk_id in disclosure map")
        for cue in self.planted_cues:
            if cue.leads_to not in ids:
                raise ValueError(f"planted cue {cue.cue!r} leads to unknown item {cue.leads_to!r}")
        return self

    @property
    def chunk_ids(self) -> List[str]:
        return [i.chunk_id for i in self.items]

    def item(self, chunk_id: str) -> Optional[DisclosureItem]:
        return next((i for i in self.items if i.chunk_id == chunk_id), None)


@lru_cache(maxsize=None)
def load_map(name: str) -> DisclosureMap:
    """Load and validate maps/<name>.json. Raises on a missing or invalid file."""
    path = MAPS_DIR / f"{name}.json"
    with path.open(encoding="utf-8") as f:
        return DisclosureMap.model_validate(json.load(f))


# ---------------------------------------------------------------------------
# Router output (what the small model returns)
# ---------------------------------------------------------------------------


class RouterDecision(BaseModel):
    """The model's label for one student turn.

    Kept free of numeric bounds and defaults so it converts cleanly to an
    OpenAI strict JSON schema; `confidence` is clamped after parsing instead.
    Use `decision_model_for(map)` to get the subclass sent to the API.
    """

    model_config = ConfigDict(extra="forbid")

    move_type: MoveType
    target_item: str
    picked_up_cue: bool
    confidence: float
    rationale: str  # one short sentence, for logs only; never shown to the persona

    @field_validator("confidence")
    @classmethod
    def _clamp_confidence(cls, v: float) -> float:
        return min(1.0, max(0.0, float(v)))

    @property
    def item_id(self) -> Optional[str]:
        """target_item as a chunk_id, or None for 'none'."""
        value = self.target_item.value if isinstance(self.target_item, Enum) else self.target_item
        return None if value == NO_ITEM else value


_decision_models: dict[str, Type[RouterDecision]] = {}


def decision_model_for(dmap: DisclosureMap) -> Type[RouterDecision]:
    """RouterDecision with target_item restricted to this map's chunk_ids + 'none'."""
    key = f"{dmap.scenario_id}@{dmap.version}"
    if key not in _decision_models:
        item_enum = Enum(  # type: ignore[misc]
            "TargetItem",
            {cid: cid for cid in dmap.chunk_ids} | {NO_ITEM: NO_ITEM},
            type=str,
        )
        _decision_models[key] = create_model(
            "RouterDecision",
            __base__=RouterDecision,
            target_item=(item_enum, ...),
        )
    return _decision_models[key]


# ---------------------------------------------------------------------------
# Policy output and per-session state
# ---------------------------------------------------------------------------


class Instruction(BaseModel):
    """What the persona is told for its next reply. Built by policy.py."""

    model_config = ConfigDict(extra="forbid")

    openness: Openness
    length: Length
    item: Optional[str]  # chunk_id being disclosed, if any
    text: str            # the one-line instruction injected before the reply
    fallback: bool       # True when the router failed or was unsure
    reason: str          # why policy chose this, for logs


class Turn(BaseModel):
    """One utterance in the interview transcript."""

    role: Literal["student", "persona"]
    text: str


class SessionState(BaseModel):
    """What the policy remembers between turns of one interview."""

    turn: int = 0
    opened_items: List[str] = Field(default_factory=list)
    last_item: Optional[str] = None
    # Which opener the persona used (persona.choose_opener). Set once at the
    # start of the session and kept for its lifetime, so the opener is stable
    # across reconnects and appears in logs.
    opener_id: Optional[str] = None
    # Set once the persona has been told to mention the planted small-talk cue
    # (persona.early_phase), so it is said once and only once.
    cue_said: bool = False
