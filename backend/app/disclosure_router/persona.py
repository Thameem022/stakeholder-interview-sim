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


class SmallTalk(BaseModel):
    """The first half-minute: small talk, then the planted cue in passing.

    The opener is only a greeting. Before the cue, each reply carries
    `chat_guidance`; the first reply at or after `cue_after_seconds` (or by
    `cue_by_turn`, whichever comes first) carries `cue_guidance` instead, which
    has the persona mention the planted cue as part of the conversation.
    """

    model_config = ConfigDict(extra="forbid")

    about: Optional[str] = Field(default=None, alias="_about")
    chat_guidance: str
    cue_guidance: str
    cue_after_seconds: float = Field(ge=0)
    cue_by_turn: int = Field(ge=1)


class TeaserPersona(BaseModel):
    model_config = ConfigDict(extra="forbid")

    about: Optional[str] = Field(default=None, alias="_about")
    openers_note: Optional[str] = Field(default=None, alias="_openers_note")
    attempts_note: Optional[str] = Field(default=None, alias="_attempts_note")
    version: str
    persona_id: str
    scenario_id: str
    disclosure_map: str
    instructions_file: str
    openers: List[Opener] = Field(min_length=1)
    # The opener every session uses unless DISCLOSURE_ROUTER_OPENER says
    # otherwise: an opener id, or "random" to rotate through them all.
    default_opener: str
    small_talk: Optional[SmallTalk] = None
    timing: Timing
    # Interviews a guest may have: the first plus retries. Each gets the full
    # interview_seconds (realtime/trial_guard.py).
    max_attempts: int = Field(default=1, ge=1)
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
        if self.default_opener not in ids and self.default_opener != RANDOM_OPENER:
            raise ValueError(f"default_opener {self.default_opener!r} is not one of the openers")
        # The scenario (and its SIC key) depends on the student being able to
        # pick the planted cues up, so each must be said somewhere: a cue
        # "said in the opener" in every opener, a "small_talk" cue in the
        # small-talk cue guidance (and in no opener, so it is said once).
        for c in dmap.planted_cues:
            cue = c.cue.lower()
            if c.said_in == "opener":
                for opener in self.openers:
                    if cue not in opener.text.lower():
                        raise ValueError(f"opener {opener.id!r} is missing the planted cue {c.cue!r}")
            elif c.said_in == "small_talk":
                if self.small_talk is None or cue not in self.small_talk.cue_guidance.lower():
                    raise ValueError(f"small_talk.cue_guidance must contain the planted cue {c.cue!r}")
                for opener in self.openers:
                    if cue in opener.text.lower():
                        raise ValueError(f"opener {opener.id!r} already says the small-talk cue {c.cue!r}")
            else:
                raise ValueError(f"planted cue {c.cue!r} has unknown said_in {c.said_in!r}")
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
      `default_opener`, which may itself be "random".
    """
    persona = load_persona(name)
    if state.opener_id:
        return persona.opener(state.opener_id), state
    if opener_id:
        chosen = persona.opener(opener_id)
    elif rng is not None:
        chosen = rng.choice(persona.openers)
    else:
        setting = os.environ.get(OPENER_ENV, "").strip() or persona.default_opener
        if setting == RANDOM_OPENER:
            chosen = random.choice(persona.openers)
        else:
            chosen = persona.opener(setting)
    return chosen, state.model_copy(update={"opener_id": chosen.id})


def opener_guidance(name: str, state: SessionState) -> str:
    """Guidance for the persona's first turn: say the session's opener, word for word."""
    if not state.opener_id:
        raise ValueError("choose_opener() must run before opener_guidance()")
    text = load_persona(name).opener(state.opener_id).text
    return f'{GUIDANCE_PREFIX} Start the interview by saying exactly this, and nothing else: "{text}"'


# What early_phase() asks of this reply.
CHAT, CUE = "chat", "cue"


def early_phase(name: str, state: SessionState, elapsed_seconds: float) -> Tuple[Optional[str], SessionState]:
    """Small talk first, then the planted cue, once, within the first half-minute.

    `state` is the state after this turn (its `turn` counts this reply).
    Returns CHAT before the cue is due, CUE for the reply that says it (and
    marks it said), and None once it has been said or when the persona has no
    small-talk phase.
    """
    st = load_persona(name).small_talk
    if st is None or state.cue_said:
        return None, state
    if elapsed_seconds >= st.cue_after_seconds or state.turn >= st.cue_by_turn:
        return CUE, state.model_copy(update={"cue_said": True})
    return CHAT, state


def turn_guidance(
    name: str, instruction: Instruction, *, wrap_up: bool = False, early: Optional[str] = None
) -> str:
    """The private line injected before the persona's reply to a student turn."""
    text = f"{GUIDANCE_PREFIX} {instruction.text}"
    st = load_persona(name).small_talk
    if st is not None and early == CHAT:
        text += f" {st.chat_guidance}"
    elif st is not None and early == CUE:
        text += f" {st.cue_guidance}"
    if wrap_up:
        text += f" {load_persona(name).wrap_up_guidance}"
    return text


def should_wrap_up(name: str, elapsed_seconds: float) -> bool:
    return elapsed_seconds >= load_persona(name).timing.wrap_up_at_seconds
