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
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings

from .policy import CONFIDENCE_FLOOR, decide
from .prompt import Q_CUE, Q_ITEM, Q_MOVE, build_decision_request, build_messages
from .schema import NO_ITEM, Instruction, RouterDecision, SessionState, Turn, decision_model_for, load_map
from .turn_log import build_record, log_turn

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-6-luna"
# Models served by POST /v1/decisions rather than Chat Completions.
DECISIONS_MODELS = {"gpt-6-luna"}
DECISIONS_URL = "https://api.openai.com/v1/decisions"
# Decisions API latency varied a lot between runs (p50 184 ms one week, ~520 ms
# the next, with a max near 1.1 s on full harness conversations). 1200 ms keeps
# most calls while still bounding the pause before Alex replies.
DEFAULT_TIMEOUT_MS = 1200
# Idle router connections stay open this long. httpx's default is 5 s, shorter
# than the gap between voice turns (student speaks, Alex answers: 10-30 s), so
# nearly every turn paid ~300 ms of TCP+TLS setup. OpenAI may still close an
# idle connection sooner; the call then just opens a new one.
KEEPALIVE_S = 90.0
# The warm-up call is off the critical path, so it may take longer than a turn.
WARMUP_TIMEOUT_MS = 5000
# Chat backend: the label is ~60 tokens of JSON; this only caps a runaway reply.
MAX_OUTPUT_TOKENS = 200


def router_model() -> str:
    return os.environ.get("DISCLOSURE_ROUTER_MODEL", DEFAULT_MODEL)


DEFAULT_BACKUP_MODEL = "gpt-5.4-mini"
# Below this much budget left, a backup call could not finish; skip it.
MIN_BACKUP_MS = 400


def router_backup_model() -> str:
    """Chat model tried when the primary call errors. Empty string disables it."""
    return os.environ.get("DISCLOSURE_ROUTER_BACKUP_MODEL", DEFAULT_BACKUP_MODEL)


def router_backend(model: str) -> str:
    override = os.environ.get("DISCLOSURE_ROUTER_BACKEND")
    if override in ("decisions", "chat"):
        return override
    return "decisions" if model in DECISIONS_MODELS else "chat"


def router_warmup_enabled() -> bool:
    """DISCLOSURE_ROUTER_WARMUP=0 turns the session-start warm-up call off."""
    return os.environ.get("DISCLOSURE_ROUTER_WARMUP", "1").strip().lower() not in ("0", "false", "no", "off")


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
        _http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {settings.openai_api_key}"},
            limits=httpx.Limits(max_keepalive_connections=20, keepalive_expiry=KEEPALIVE_S),
        )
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
    # Every call made for this turn (primary, then backup if used), in order.
    attempts: List[Dict[str, Any]] = Field(default_factory=list)
    used_backup: bool = False
    # Decisions backend: where the call spent its time (see CallTrace).
    diagnostics: Optional[Dict[str, Any]] = None


class CallTrace:
    """Where one Decisions call spent its time, from httpx's trace hook.

    httpx reports connection and HTTP events (``connection.connect_tcp.*``,
    ``connection.start_tls.*``, ``http11.receive_response_headers.*``, ...).
    The first time each is seen is kept, so after a call (or a timeout that
    cancelled it) ``summary()`` can say whether a new connection was opened,
    how long TCP/TLS took, how long the server took to answer, and which stage
    the call was in when it ran out of time.
    """

    # Last event seen -> the stage the call was in (or had just finished).
    _STAGES = [
        ("receive_response_body", "reading_body"),
        ("receive_response_headers", "waiting_for_server"),
        ("send_request_body", "sending"),
        ("send_request_headers", "sending"),
        ("start_tls", "tls_handshake"),
        ("connect_tcp", "connecting"),
    ]

    def __init__(self) -> None:
        self.start = time.perf_counter()
        self.events: Dict[str, int] = {}
        self.last: Optional[str] = None
        self.status: Optional[int] = None
        self.request_id: Optional[str] = None
        self.processing_ms: Optional[int] = None

    def _now(self) -> int:
        return int((time.perf_counter() - self.start) * 1000)

    async def __call__(self, event: str, info: Dict[str, Any]) -> None:
        self.events.setdefault(event, self._now())
        # Cleanup after a cancelled call (response_closed, close) is not a stage.
        if "close" not in event:
            self.last = event

    def record_response(self, resp: httpx.Response) -> None:
        self.status = resp.status_code
        self.request_id = resp.headers.get("x-request-id")
        try:
            self.processing_ms = int(resp.headers.get("openai-processing-ms", ""))
        except ValueError:
            self.processing_ms = None

    def _at(self, suffix: str) -> Optional[int]:
        for name, ms in self.events.items():
            if name.endswith(suffix):
                return ms
        return None

    def _span(self, started: str, complete: str, now: int) -> Optional[int]:
        a = self._at(started)
        if a is None:
            return None
        b = self._at(complete)
        return (b if b is not None else now) - a  # still open: time so far

    def summary(self) -> Dict[str, Any]:
        now = self._now()
        stage = "before_request"  # waiting for a pooled connection, or never started
        if self.status is not None:
            stage = "done"  # a response arrived (mocked transports fire no trace events)
        elif self.last:
            stage = next((st for key, st in self._STAGES if key in self.last), self.last)
        first = min(self.events.values()) if self.events else None
        return {
            "stage": stage,
            "new_connection": self._at("connect_tcp.started") is not None,
            "queue_ms": first,
            "tcp_ms": self._span("connect_tcp.started", "connect_tcp.complete", now),
            "tls_ms": self._span("start_tls.started", "start_tls.complete", now),
            "server_ms": self._span("receive_response_headers.started", "receive_response_headers.complete", now),
            "openai_processing_ms": self.processing_ms,
            "status": self.status,
            "request_id": self.request_id,
        }

    def describe(self) -> str:
        """One readable phrase for log lines, e.g. 'while waiting_for_server (new connection, tls 310 ms, server 880 ms)'."""
        d = self.summary()
        bits = ["new connection" if d["new_connection"] else "reused connection"]
        for key, label in (("tcp_ms", "tcp"), ("tls_ms", "tls"), ("server_ms", "server")):
            if d[key] is not None:
                bits.append(f"{label} {d[key]} ms")
        if d["request_id"]:
            bits.append(f"request {d['request_id']}")
        return f"while {d['stage']} ({', '.join(bits)})"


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


async def _decisions(
    name, turns, state, model, timeout_s, http, trace: Optional[CallTrace] = None
) -> Tuple[Optional[RouterDecision], Optional[str], Dict]:
    body = build_decision_request(name, turns, state, model)
    resp = await (http or _get_http()).post(
        DECISIONS_URL, json=body, timeout=timeout_s, extensions={"trace": trace} if trace else None
    )
    if trace:
        trace.record_response(resp)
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


async def _attempt(
    name: str,
    turns: Sequence[Turn],
    state: SessionState,
    model: str,
    timeout_s: float,
    client: Optional[AsyncOpenAI],
    http_client: Optional[httpx.AsyncClient],
    backend: Optional[str] = None,
) -> ClassifyResult:
    """One call to one backend. Never raises for API problems."""
    backend = backend or router_backend(model)
    start = time.perf_counter()

    def elapsed() -> int:
        return int((time.perf_counter() - start) * 1000)

    trace = CallTrace() if backend == "decisions" else None

    def diag() -> Optional[Dict[str, Any]]:
        return trace.summary() if trace else None

    def where() -> str:
        return f" {trace.describe()}" if trace else ""

    call = (
        _decisions(name, turns, state, model, timeout_s, http_client, trace)
        if backend == "decisions"
        else _chat(name, turns, state, model, timeout_s, client)
    )
    try:
        decision, error, extra = await asyncio.wait_for(call, timeout=timeout_s)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        logger.warning("disclosure router (%s) timed out after %d ms%s", backend, elapsed(), where())
        return ClassifyResult(
            decision=None, model=model, backend=backend, latency_ms=elapsed(), error="timeout", diagnostics=diag()
        )
    except Exception as e:  # network, auth, rate limit, schema rejection, bad JSON...
        logger.warning("disclosure router (%s) call failed: %s%s", backend, e, where())
        return ClassifyResult(
            decision=None,
            model=model,
            backend=backend,
            latency_ms=elapsed(),
            error=f"api_error: {type(e).__name__}: {e}"[:300],
            diagnostics=diag(),
        )

    if error:
        logger.warning("disclosure router (%s) returned no decision: %s%s", backend, error, where())
    return ClassifyResult(
        decision=decision, model=model, backend=backend, latency_ms=elapsed(), error=error,
        diagnostics=diag(), **extra
    )


def _summary(r: ClassifyResult) -> Dict[str, Any]:
    return {
        "backend": r.backend,
        "model": r.model,
        "latency_ms": r.latency_ms,
        "error": r.error,
        "diagnostics": r.diagnostics,
    }


async def classify(
    name: str,
    turns: Sequence[Turn],
    state: SessionState,
    *,
    client: Optional[AsyncOpenAI] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    model: Optional[str] = None,
    timeout_ms: Optional[int] = None,
    backup_model: Optional[str] = None,
) -> ClassifyResult:
    """Label the latest student turn. Never raises for API problems.

    The timeout is the budget for the whole turn. If the primary call fails
    with an error (not a timeout) and enough of that budget is left, the
    backup model gets one try with what remains. A timeout leaves no time, and
    a low-confidence answer is not an error, so neither triggers the backup.
    """
    model = model or router_model()
    backup = router_backup_model() if backup_model is None else backup_model
    budget_ms = timeout_ms or router_timeout_ms()
    build_messages(name, turns, state)  # validate input up front: bad input is a caller bug, not an API failure

    start = time.perf_counter()
    primary = await _attempt(name, turns, state, model, budget_ms / 1000, client, http_client)
    attempts = [_summary(primary)]

    remaining_ms = budget_ms - int((time.perf_counter() - start) * 1000)
    if (
        primary.decision is None
        and primary.error not in (None, "timeout")
        and backup
        and backup != model
        and remaining_ms >= MIN_BACKUP_MS
    ):
        logger.warning(
            "disclosure router: %s failed (%s); trying backup %s with %d ms left",
            model, primary.error, backup, remaining_ms,
        )
        # The backend override applies to the primary only; the backup's family follows its name.
        backup_backend = "decisions" if backup in DECISIONS_MODELS else "chat"
        second = await _attempt(
            name, turns, state, backup, remaining_ms / 1000, client, http_client, backend=backup_backend
        )
        attempts.append(_summary(second))
        total = int((time.perf_counter() - start) * 1000)
        return second.model_copy(update={"latency_ms": total, "attempts": attempts, "used_backup": True})

    return primary.model_copy(update={"attempts": attempts})


async def warm_up(
    name: str,
    turns: Sequence[Turn],
    state: SessionState,
    *,
    http_client: Optional[httpx.AsyncClient] = None,
    model: Optional[str] = None,
) -> Optional[ClassifyResult]:
    """One throwaway router call at session start. Never raises.

    It opens the HTTPS connection (kept for KEEPALIVE_S) and warms OpenAI's
    prompt cache for this scenario's system prompt, so the student's first
    real turn does not pay for either. Its label is discarded and nothing is
    saved. Only the Decisions backend is warmed; the chat backup stays cold.
    """
    model = model or router_model()
    if router_backend(model) != "decisions":
        return None
    try:
        r = await _attempt(name, turns, state, model, WARMUP_TIMEOUT_MS / 1000, None, http_client, backend="decisions")
    except Exception as e:  # never let a warm-up break anything
        logger.warning("disclosure router warm-up failed: %s", e)
        return None
    d = r.diagnostics or {}
    logger.info(
        "disclosure router warm-up: %d ms error=%s new_conn=%s tcp_ms=%s tls_ms=%s server_ms=%s cached_tokens=%s",
        r.latency_ms, r.error, d.get("new_connection"), d.get("tcp_ms"), d.get("tls_ms"),
        d.get("server_ms"), r.cached_tokens,
    )
    return r


async def route(
    name: str,
    turns: Sequence[Turn],
    state: SessionState,
    *,
    client: Optional[AsyncOpenAI] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    model: Optional[str] = None,
    timeout_ms: Optional[int] = None,
    backup_model: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Tuple[Instruction, SessionState, ClassifyResult]:
    """Classify the latest student turn and decide what the persona may say.

    Returns the instruction for the persona's next reply, the updated session
    state, and the raw classification. Every call writes one turn record
    (turn_log.py).
    """
    result = await classify(
        name, turns, state, client=client, http_client=http_client, model=model,
        timeout_ms=timeout_ms, backup_model=backup_model,
    )
    instruction, new_state = decide(name, result.decision, state)
    log_turn(build_record(name, result, instruction, state, new_state, session_id=session_id))
    return instruction, new_state, result
