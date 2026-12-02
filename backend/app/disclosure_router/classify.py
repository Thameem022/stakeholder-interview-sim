"""The router model call, and `route()`: classify then apply policy.

Two backends produce the same RouterDecision, so policy.py never knows which
one ran:

- "decisions" (default): OpenAI Decisions API, POST /v1/decisions with
  gpt-6-luna. It answers fixed choices with a probability for each option
  and was ~4x faster than chat models on our eval set (p50 160 ms).
- "chat": Chat Completions with Structured Outputs (e.g. gpt-5.4-mini). Kept
  as an alternative if the Decisions API is unavailable.

The backend follows the model name (DECISIONS_MODELS) unless
DISCLOSURE_ROUTER_BACKEND overrides it.

The call is built to never hold up the interview:

- one attempt only (no retries) with a hard timeout;
- any failure (timeout, API error, refusal, bad output) returns decision=None,
  and policy.decide turns None into the safe default instruction.

So `route()` always returns an instruction within roughly the timeout.

Settings are read from the environment for now so this package changes no
existing file. They move into app/config.py when the router is wired in.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict

from app.config import settings

from .policy import CONFIDENCE_FLOOR, decide
from .prompt import Q_CUE, Q_ITEM, Q_MOVE, build_decision_request, build_messages
from .schema import NO_ITEM, Instruction, RouterDecision, SessionState, Turn, decision_model_for, load_map

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-6-luna"
# Models served by POST /v1/decisions rather than Chat Completions.
DECISIONS_MODELS = {"gpt-6-luna"}
DECISIONS_URL = "https://api.openai.com/v1/decisions"
DEFAULT_TIMEOUT_MS = 800
# Chat backend: the label is ~60 tokens of JSON; this only caps a runaway reply.
MAX_OUTPUT_TOKENS = 200


def router_model() -> str:
    return os.environ.get("DISCLOSURE_ROUTER_MODEL", DEFAULT_MODEL)


def router_backend(model: str) -> str:
    override = os.environ.get("DISCLOSURE_ROUTER_BACKEND")
    if override in ("decisions", "chat"):
        return override
    return "decisions" if model in DECISIONS_MODELS else "chat"


def router_timeout_ms() -> int:
    try:
        return int(os.environ.get("DISCLOSURE_ROUTER_TIMEOUT_MS", DEFAULT_TIMEOUT_MS))
    except ValueError:
        return DEFAULT_TIMEOUT_MS


def model_params(model: str) -> dict:
    """Chat backend request settings per model family.

    GPT-5-family models are reasoning models: they reject `temperature` and
    spend latency on hidden reasoning unless told not to. 5.1+ accepts
    reasoning_effort="none"; the original gpt-5 line's lowest is "minimal".
    """
    if model.startswith("gpt-5"):
        effort = os.environ.get("DISCLOSURE_ROUTER_REASONING_EFFORT")
        if not effort:
            effort = "minimal" if model.startswith(("gpt-5-", "gpt-5.0")) or model == "gpt-5" else "none"
        return {"reasoning_effort": effort, "max_completion_tokens": MAX_OUTPUT_TOKENS * 4}
    return {"temperature": 0, "max_completion_tokens": MAX_OUTPUT_TOKENS}


_client: Optional[AsyncOpenAI] = None
_http: Optional[httpx.AsyncClient] = None


def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        # max_retries=0: a retry would blow the latency budget; fall back instead.
        _client = AsyncOpenAI(api_key=settings.openai_api_key, max_retries=0)
    return _client


def _get_http() -> httpx.AsyncClient:
    # The installed openai SDK has no client.decisions yet, so call it directly
    # rather than upgrading a package the rest of the app depends on.
    global _http
    if _http is None:
        _http = httpx.AsyncClient(headers={"Authorization": f"Bearer {settings.openai_api_key}"})
    return _http


class ClassifyResult(BaseModel):
    """One router call, with what logging needs."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    decision: Optional[RouterDecision]
    model: str
    backend: str = "chat"
    latency_ms: int
    error: Optional[str] = None  # "timeout", "refusal", "api_error: ...", etc.
    input_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    # Decisions backend: per-question probabilities, for logs and calibration.
    probabilities: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# Backends. Each returns (decision or None, error or None, extra result fields)
# and may raise; classify() handles timing, timeouts and exceptions.
# ---------------------------------------------------------------------------


async def _chat(name, turns, state, model, timeout_s, client) -> Tuple[Optional[RouterDecision], Optional[str], Dict]:
    completion = await (client or _get_client()).chat.completions.parse(
        model=model,
        messages=build_messages(name, turns, state),
        response_format=decision_model_for(load_map(name)),
        timeout=timeout_s,
        **model_params(model),
    )
    usage = getattr(completion, "usage", None)
    extra = {
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None),
        "cached_tokens": getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None),
    }
    message = completion.choices[0].message if completion.choices else None
    if message is None:
        return None, "empty_response", extra
    if getattr(message, "refusal", None):
        return None, "refusal", extra
    if message.parsed is None:
        return None, "unparsed", extra
    return message.parsed, None, extra


def decision_from_answers(name: str, answers: List[Dict]) -> Tuple[Optional[RouterDecision], Optional[str]]:
    """Map Decisions API answers onto a RouterDecision.

    confidence is the move_type confidence: that label is what the policy
    branches on first. A topic the API is unsure of is dropped to "none"
    rather than failing the whole turn, so the policy treats it as "no known
    topic" (a follow-up then continues the last topic; other moves stay at
    the general level). That keeps the move label usable when only the topic
    is ambiguous, e.g. a blame turn that touches no listed topic.
    """
    by_name = {a.get("name"): a for a in answers}
    move_a, item_a, cue_a = by_name.get(Q_MOVE), by_name.get(Q_ITEM), by_name.get(Q_CUE)
    if any(a is None for a in (move_a, item_a, cue_a)):
        return None, "missing_answer"
    if any(a.get("type") == "refusal" for a in (move_a, item_a, cue_a)):
        return None, "refusal"

    item = item_a["choice"]
    item_conf = float(item_a.get("confidence", 0.0))
    if item_conf < CONFIDENCE_FLOOR:
        item = NO_ITEM

    Decision = decision_model_for(load_map(name))
    try:
        decision = Decision(
            move_type=move_a["choice"],
            target_item=item,
            picked_up_cue=float(cue_a.get("probability", 0.0)) > 0.5,
            confidence=float(move_a.get("confidence", 0.0)),
            rationale=(
                f"decisions: move {move_a['choice']} {float(move_a.get('confidence', 0)):.2f}, "
                f"topic {item_a['choice']} {item_conf:.2f}"
            ),
        )
    except Exception as e:  # a value outside our enums
        return None, f"unparsed: {e}"[:200]
    return decision, None


async def _decisions(name, turns, state, model, timeout_s, http) -> Tuple[Optional[RouterDecision], Optional[str], Dict]:
    body = build_decision_request(name, turns, state, model)
    resp = await (http or _get_http()).post(DECISIONS_URL, json=body, timeout=timeout_s)
    if resp.status_code >= 400:
        return None, f"api_error: HTTP {resp.status_code}: {resp.text[:200]}", {}
    data = resp.json()
    usage = data.get("usage") or {}
    answers = data.get("answers") or []
    extra = {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cached_tokens": (usage.get("input_tokens_details") or {}).get("cached_tokens"),
        "probabilities": {
            a.get("name"): a.get("probabilities", a.get("probability")) for a in answers if a.get("name")
        },
    }
    decision, error = decision_from_answers(name, answers)
    return decision, error, extra


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def classify(
    name: str,
    turns: Sequence[Turn],
    state: SessionState,
    *,
    client: Optional[AsyncOpenAI] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    model: Optional[str] = None,
    timeout_ms: Optional[int] = None,
) -> ClassifyResult:
    """Label the latest student turn. Never raises for API problems."""
    model = model or router_model()
    backend = router_backend(model)
    timeout_s = (timeout_ms or router_timeout_ms()) / 1000
    build_messages(name, turns, state)  # validate input up front: bad input is a caller bug, not an API failure

    start = time.perf_counter()

    def elapsed() -> int:
        return int((time.perf_counter() - start) * 1000)

    call = (
        _decisions(name, turns, state, model, timeout_s, http_client)
        if backend == "decisions"
        else _chat(name, turns, state, model, timeout_s, client)
    )
    try:
        decision, error, extra = await asyncio.wait_for(call, timeout=timeout_s)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        logger.warning("disclosure router (%s) timed out after %d ms", backend, elapsed())
        return ClassifyResult(decision=None, model=model, backend=backend, latency_ms=elapsed(), error="timeout")
    except Exception as e:  # network, auth, rate limit, schema rejection, bad JSON...
        logger.warning("disclosure router (%s) call failed: %s", backend, e)
        return ClassifyResult(
            decision=None,
            model=model,
            backend=backend,
            latency_ms=elapsed(),
            error=f"api_error: {type(e).__name__}: {e}"[:300],
        )

    if error:
        logger.warning("disclosure router (%s) returned no decision: %s", backend, error)
    return ClassifyResult(
        decision=decision, model=model, backend=backend, latency_ms=elapsed(), error=error, **extra
    )


async def route(
    name: str,
    turns: Sequence[Turn],
    state: SessionState,
    *,
    client: Optional[AsyncOpenAI] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    model: Optional[str] = None,
    timeout_ms: Optional[int] = None,
) -> Tuple[Instruction, SessionState, ClassifyResult]:
    """Classify the latest student turn and decide what the persona may say.

    Returns the instruction for the persona's next reply, the updated session
    state, and the raw classification (for logging).
    """
    result = await classify(
        name, turns, state, client=client, http_client=http_client, model=model, timeout_ms=timeout_ms
    )
    instruction, new_state = decide(name, result.decision, state)
    return instruction, new_state, result
