"""Teaser persona: the persona's full prompt plus the teaser block, and the
per-turn guidance text the persona receives before each reply.

Reads the existing persona prompt through app.personas.prompt_assembly
without changing it; the teaser text is appended last so it wins where the
two conflict (as the trial instructions already do in realtime/token.py).
"""

from __future__ import annotations

import json
import os
import random
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.personas.prompt_assembly import build_persona_system_prompt

from .schema import Instruction, SessionState, load_map

PERSONAS_DIR = Path(__file__).parent / "personas"

GUIDANCE_PREFIX = "TURN GUIDANCE (private, never mention it):"


class Timing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interview_seconds: int = Field(gt=0)
    wrap_up_at_seconds: int = Field(gt=0)

    @model_validator(mode="after")
    def _wrap_before_end(self) -> "Timing":
        if self.wrap_up_at_seconds >= self.interview_seconds:
            raise ValueError("wrap_up_at_seconds must be before interview_seconds")
        return self


class Opener(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    text: str


class TeaserPersona(BaseModel):
    model_config = ConfigDict(extra="forbid")

    about: Optional[str] = Field(default=None, alias="_about")
    openers_note: Optional[str] = Field(default=None, alias="_openers_note")
    version: str
    persona_id: str
    scenario_id: str
    disclosure_map: str
    instructions_file: str
    openers: List[Opener] = Field(min_length=1)
    # The opener every session uses unless DISCLOSURE_ROUTER_OPENER says otherwise.
    default_opener: str
    timing: Timing
    wrap_up_guidance: str

    @model_validator(mode="after")
    def _matches_map(self) -> "TeaserPersona":
        dmap = load_map(self.disclosure_map)
        if dmap.persona_id != self.persona_id or dmap.scenario_id != self.scenario_id:
            raise ValueError(
                f"persona {self.persona_id}/{self.scenario_id} does not match disclosure map "
                f"{dmap.persona_id}/{dmap.scenario_id}"
            )
        if not (PERSONAS_DIR / self.instructions_file).is_file():
            raise ValueError(f"missing instructions file {self.instructions_file}")

        ids = [o.id for o in self.openers]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate opener id")
        if self.default_opener not in ids:
            raise ValueError(f"default_opener {self.default_opener!r} is not one of the openers")
        # Every opener must carry the cues planted "in the opener": the scenario
        # (and its SIC key) depends on the student being able to pick them up.
        planted = [c.cue for c in dmap.planted_cues if c.said_in == "opener"]
        for opener in self.openers:
            for cue in planted:
                if cue.lower() not in opener.text.lower():
                    raise ValueError(f"opener {opener.id!r} is missing the planted cue {cue!r}")
        return self

    def opener(self, opener_id: str) -> Opener:
        for o in self.openers:
            if o.id == opener_id:
                return o
        raise KeyError(f"unknown opener {opener_id!r}")


@lru_cache(maxsize=None)
def load_persona(name: str) -> TeaserPersona:
    """Load and validate personas/<name>.json. Raises on a missing or invalid file."""
    with (PERSONAS_DIR / f"{name}.json").open(encoding="utf-8") as f:
        return TeaserPersona.model_validate(json.load(f))


def teaser_block(name: str) -> str:
    persona = load_persona(name)
    return (PERSONAS_DIR / persona.instructions_file).read_text(encoding="utf-8").strip()


def build_instructions(name: str) -> str:
    """Full session instructions: the persona's standard prompt, then the teaser block.

    Not cached: the standard prompt embeds today's date.
    """
    persona = load_persona(name)
    return f"{build_persona_system_prompt(persona.persona_id)}\n\n{teaser_block(name)}"


# DISCLOSURE_ROUTER_OPENER: unset uses the persona's default_opener (the
# spec's line), "random" rotates through all openers, an opener id forces one.
OPENER_ENV = "DISCLOSURE_ROUTER_OPENER"
RANDOM_OPENER = "random"


def choose_opener(
    name: str,
    state: SessionState,
    *,
    opener_id: Optional[str] = None,
    rng: Optional[random.Random] = None,
) -> Tuple[Opener, SessionState]:
    """Pick the session's opener and record it in the state.

    - If the state already has an opener, it is kept (a reconnect or retry must
      not change how the interview started).
    - Otherwise `opener_id` forces one (tests, scripted transcripts), and `rng`
      picks one at random with that generator.
    - Otherwise DISCLOSURE_ROUTER_OPENER decides; unset means the persona's
      `default_opener`. The SES teaser spec asks for its exact opener in 10 of
      10 runs, so that is the default and the variants are opt-in.
    """
    persona = load_persona(name)
    if state.opener_id:
        return persona.opener(state.opener_id), state
    if opener_id:
        chosen = persona.opener(opener_id)
    elif rng is not None:
        chosen = rng.choice(persona.openers)
    else:
        setting = os.environ.get(OPENER_ENV, "").strip()
        if setting == RANDOM_OPENER:
            chosen = random.choice(persona.openers)
        else:
            chosen = persona.opener(setting or persona.default_opener)
    return chosen, state.model_copy(update={"opener_id": chosen.id})


def opener_guidance(name: str, state: SessionState) -> str:
    """Guidance for the persona's first turn: say the session's opener, word for word."""
    if not state.opener_id:
        raise ValueError("choose_opener() must run before opener_guidance()")
    text = load_persona(name).opener(state.opener_id).text
    return f'{GUIDANCE_PREFIX} Start the interview by saying exactly this, and nothing else: "{text}"'


def turn_guidance(name: str, instruction: Instruction, *, wrap_up: bool = False) -> str:
    """The private line injected before the persona's reply to a student turn."""
    text = f"{GUIDANCE_PREFIX} {instruction.text}"
    if wrap_up:
        text += f" {load_persona(name).wrap_up_guidance}"
    return text


def should_wrap_up(name: str, elapsed_seconds: float) -> bool:
    return elapsed_seconds >= load_persona(name).timing.wrap_up_at_seconds
