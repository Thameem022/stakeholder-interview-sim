"""Voice wiring for the disclosure router (trial interviews only).

Two pieces, both inert unless settings.disclosure_router_enabled is on:

1. Session setup, called from realtime/token.py when a trial guest mints a
   token: `apply_teaser_config` swaps Alex's realtime config to the teaser
   (teaser instructions, no retrieval tool, no automatic replies), and
   `init_routing` picks the opener, stores the router's SessionState in
   the session row's existing `metadata` column (no migration needed), and
   starts a background warm-up call so the first student turn is not cold.

2. POST /api/realtime/route, called by the browser after each student
   transcript. It routes the turn and returns the private guidance line the
   browser adds to the conversation before asking Alex to reply.

The browser owns the realtime connection; this endpoint only decides what Alex
may say next. It never blocks the reply for long: route() is bounded by the
router timeout and always returns guidance (the safe default if the router
failed).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Annotated, Any, Dict, List, Optional, Set, Tuple
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth.dependencies import CurrentUser, rate_limited, require_user
from app.config import settings
from app.db import get_pool
from app.realtime.trial_guard import check_trial_time

from .classify import route, router_warmup_enabled, warm_up
from .persona import (
    build_instructions,
    choose_opener,
    early_phase,
    load_persona,
    opener_guidance,
    should_wrap_up,
    turn_guidance,
)
from .schema import SessionState, Turn, load_map

logger = logging.getLogger(__name__)

router = APIRouter()

TEASER = "alex_teaser"
META_KEY = "disclosure_router"
# A five-minute interview holds 8-12 student turns; this leaves room for retries.
_ROUTE_LIMIT = ("realtime-route", 120, 3600)
_MAX_TEXT = 2000


def routing_enabled_for(user: CurrentUser) -> bool:
    return bool(settings.disclosure_router_enabled and user.is_trial)


def session_scenario_id(metadata: Any) -> Optional[str]:
    """The teaser's scenario_id if this session was minted with routing, else None.

    Scoring uses this to pick the teaser SIC key; any other session (students,
    the router-off trial) keeps its persona's full key.
    """
    meta = json.loads(metadata) if isinstance(metadata, str) else (metadata or {})
    stored = meta.get(META_KEY) or {}
    if stored.get("scenario") == TEASER:
        return load_persona(TEASER).scenario_id
    return None


def check_teaser_ready() -> None:
    """Fail fast (at startup) if the routed teaser cannot be scored.

    The spec: a missing teaser key must fail at startup and never fall back to
    the 15-item catalogue. Also checks the key and the disclosure map name the
    same four items, since the router opens what the key grades.
    """
    from app.evaluation.sic_key_files import load_scenario_config, load_scenario_key

    persona = load_persona(TEASER)
    key = load_scenario_key(persona.persona_id, persona.scenario_id)
    load_scenario_config(persona.scenario_id)  # IQR Block B/E and the moment cap
    key_ids = {i["chunk_id"] for i in key["sic_catalog"]}
    map_ids = {i.chunk_id for i in load_map(persona.disclosure_map).items}
    if key_ids != map_ids:
        raise ValueError(f"teaser SIC key items {sorted(key_ids)} do not match the disclosure map {sorted(map_ids)}")


# ---------------------------------------------------------------------------
# Session setup (called from token.py)
# ---------------------------------------------------------------------------


def apply_teaser_config(session_config: Dict[str, Any]) -> Dict[str, Any]:
    """Turn a standard realtime session config into the routed teaser config.

    - instructions: Alex's full prompt plus the teaser block (no old trial text)
    - no retrieve_context tool: the canon is in the prompt, and items 2-4 reach
      Alex only through turn guidance
    - create_response=False: the browser asks for each reply after adding
      that turn's guidance, so Alex can never answer before the router has
    """
    session_config["instructions"] = build_instructions(TEASER)
    session_config.pop("tools", None)
    session_config.pop("tool_choice", None)
    session_config["audio"]["input"]["turn_detection"]["create_response"] = False
    return session_config


async def _save_state(session_id: UUID, user_id: UUID, state: SessionState) -> None:
    payload = json.dumps({"scenario": TEASER, "state": state.model_dump()})
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE interview_sessions
               SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object($3::text, $4::jsonb)
             WHERE id = $1 AND user_id = $2
            """,
            session_id,
            user_id,
            META_KEY,
            payload,
        )


# Strong references to running warm-ups: asyncio keeps only weak ones, so an
# unreferenced task can be garbage-collected before it finishes.
_warmups: Set["asyncio.Task[Any]"] = set()


def start_warm_up(opener_text: str, state: SessionState) -> Optional["asyncio.Task[Any]"]:
    """Fire the router warm-up in the background; the token response does not wait.

    The browser still has to connect and Alex has to say the opener, so the
    warm-up normally finishes long before the student's first turn.
    """
    if not router_warmup_enabled():
        return None
    turns = [Turn(role="persona", text=opener_text), Turn(role="student", text="Hello.")]
    task = asyncio.create_task(warm_up(TEASER, turns, state))
    _warmups.add(task)
    task.add_done_callback(_warmups.discard)
    return task


async def init_routing(session_id: UUID, user_id: UUID) -> str:
    """Pick the opener, store the initial state, start the warm-up, and return the opener guidance."""
    opener, state = choose_opener(TEASER, SessionState())
    await _save_state(session_id, user_id, state)
    start_warm_up(opener.text, state)
    return opener_guidance(TEASER, state)


# ---------------------------------------------------------------------------
# POST /realtime/route
# ---------------------------------------------------------------------------


class RouteRequest(BaseModel):
    session_id: str
    text: str


class RouteResponse(BaseModel):
    guidance: str
    wrap_up: bool
    fallback: bool
    turn: int


def _turns_from_transcript(raw: Any, latest: str) -> List[Turn]:
    """Saved transcript as router turns, ending with the latest student text.

    The browser saves the student's turn and calls /route at the same time, so
    the text may or may not be saved yet; it is added unless it already is.
    """
    items = json.loads(raw) if isinstance(raw, str) else (raw or [])
    turns = [
        Turn(role="student" if t.get("role") == "user" else "persona", text=t.get("text", ""))
        for t in items
        if t.get("text")
    ]
    if not (turns and turns[-1].role == "student" and turns[-1].text.strip() == latest):
        turns.append(Turn(role="student", text=latest))
    return turns


async def _load(session_id: UUID, user_id: UUID) -> Optional[Tuple[Any, Any, float]]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT transcript, metadata, extract(epoch FROM now() - started_at) AS elapsed
              FROM interview_sessions
             WHERE id = $1 AND user_id = $2
            """,
            session_id,
            user_id,
        )
    if row is None:
        return None
    return row["transcript"], row["metadata"], float(row["elapsed"] or 0)


@router.post(
    "/realtime/route",
    response_model=RouteResponse,
    dependencies=[Depends(rate_limited(*_ROUTE_LIMIT))],
)
async def route_turn(
    req: RouteRequest, user: Annotated[CurrentUser, Depends(require_user)]
) -> RouteResponse:
    if not routing_enabled_for(user):
        raise HTTPException(status_code=404, detail="not found")
    try:
        sid = UUID(req.session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid session_id")
    text = " ".join(req.text.split())[:_MAX_TEXT]
    if not text:
        raise HTTPException(status_code=400, detail="text required")

    await check_trial_time(user)

    # Someone else's session looks exactly like a missing one.
    loaded = await _load(sid, user.id)
    if loaded is None:
        raise HTTPException(status_code=404, detail="session not found")
    transcript, metadata, elapsed = loaded

    meta = json.loads(metadata) if isinstance(metadata, str) else (metadata or {})
    stored = meta.get(META_KEY)
    if not stored or stored.get("scenario") != TEASER:
        raise HTTPException(status_code=409, detail="routing is not set up for this session")
    state = SessionState.model_validate(stored.get("state") or {})

    instruction, new_state, _ = await route(
        TEASER, _turns_from_transcript(transcript, text), state, session_id=str(sid)
    )
    wrap = should_wrap_up(TEASER, elapsed)
    early, new_state = early_phase(TEASER, new_state, elapsed)
    await _save_state(sid, user.id, new_state)

    return RouteResponse(
        guidance=turn_guidance(TEASER, instruction, wrap_up=wrap, early=early),
        wrap_up=wrap,
        fallback=instruction.fallback,
        turn=new_state.turn,
    )
