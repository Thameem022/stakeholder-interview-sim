"""Router reliability: chat backup when the Decisions API errors, and per-turn logs.
Mocked HTTP and a fake OpenAI client; no API calls."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from app.disclosure_router.classify import MIN_BACKUP_MS, classify, route
from app.disclosure_router.schema import SessionState, Turn, decision_model_for, load_map

NAME = "alex_teaser"
LUNA = "gpt-6-luna"
BACKUP = "gpt-5.4-mini"
Decision = decision_model_for(load_map(NAME))
TURNS = [
    Turn(role="persona", text="I've got about five minutes before a coordination meeting with Public Works."),
    Turn(role="student", text="You mentioned Public Works. How much of your week goes to that?"),
]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("DISCLOSURE_ROUTER_BACKUP_MODEL", raising=False)
    monkeypatch.delenv("DISCLOSURE_ROUTER_BACKEND", raising=False)
    monkeypatch.delenv("DISCLOSURE_ROUTER_LOG_PATH", raising=False)


class FakeChat:
    """Stands in for AsyncOpenAI: the backup model's chat.completions.parse."""

    def __init__(self, parsed=None, raises=None, delay=0.0):
        self.calls = []
        self._parsed, self._raises, self._delay = parsed, raises, delay
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self._parse))

    async def _parse(self, **kwargs):
        self.calls.append(kwargs)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._raises:
            raise self._raises
        msg = SimpleNamespace(parsed=self._parsed, refusal=None)
        usage = SimpleNamespace(prompt_tokens=2300, completion_tokens=60,
                                prompt_tokens_details=SimpleNamespace(cached_tokens=0))
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


def staff():
    return Decision(move_type="follow_up", target_item="alex_teaser_t2_staff_time",
                    picked_up_cue=True, confidence=0.9, rationale="backup")


def decisions_http(status=200, payload=None, delay=0.0):
    async def handler(request):
        if delay:
            await asyncio.sleep(delay)
        return httpx.Response(status, json=payload or {"error": {"message": "Decision inference is unavailable."}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def ok_answers():
    return {
        "model": LUNA,
        "answers": [
            {"type": "choice", "name": "move_type", "choice": "follow_up", "confidence": 0.97,
             "probabilities": [{"value": "follow_up", "probability": 0.97},
                               {"value": "targeted", "probability": 0.02},
                               {"value": "general", "probability": 0.01},
                               {"value": "blame", "probability": 0.0}]},
            {"type": "choice", "name": "target_item", "choice": "alex_teaser_t2_staff_time", "confidence": 0.93,
             "probabilities": [{"value": "alex_teaser_t2_staff_time", "probability": 0.93}]},
            {"type": "predicate", "name": "picked_up_cue", "probability": 0.91},
        ],
        "usage": {"input_tokens": 2700, "input_tokens_details": {"cached_tokens": 2100}, "output_tokens": 0},
    }


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------


async def test_503_switches_to_backup_chat_model():
    chat = FakeChat(parsed=staff())
    async with decisions_http(503) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA)
    assert r.used_backup
    assert r.backend == "chat" and r.model == BACKUP
    assert r.decision.item_id == "alex_teaser_t2_staff_time"
    assert [a["backend"] for a in r.attempts] == ["decisions", "chat"]
    assert r.attempts[0]["error"].startswith("api_error: HTTP 503")
    assert chat.calls[0]["model"] == BACKUP


async def test_backup_gets_only_the_remaining_budget():
    chat = FakeChat(parsed=staff(), delay=2.0)
    async with decisions_http(503) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA, timeout_ms=600)
    assert r.used_backup and r.error == "timeout"
    assert r.latency_ms < 1000  # primary + backup stayed inside the 600 ms budget (plus overhead)


async def test_timeout_does_not_trigger_backup():
    chat = FakeChat(parsed=staff())
    async with decisions_http(200, ok_answers(), delay=2.0) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA, timeout_ms=300)
    assert r.error == "timeout" and not r.used_backup
    assert not chat.calls and len(r.attempts) == 1


async def test_no_backup_when_too_little_budget_left():
    chat = FakeChat(parsed=staff())
    async with decisions_http(503, delay=(MIN_BACKUP_MS + 100) / 1000) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA,
                           timeout_ms=MIN_BACKUP_MS + 300)
    assert not r.used_backup and not chat.calls


async def test_success_and_low_confidence_do_not_trigger_backup():
    chat = FakeChat(parsed=staff())
    async with decisions_http(200, ok_answers()) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA)
    assert r.error is None and not r.used_backup and not chat.calls

    low = ok_answers()
    low["answers"][0]["confidence"] = 0.3
    async with decisions_http(200, low) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA)
    assert r.decision is not None and not r.used_backup and not chat.calls


async def test_backup_disabled_by_empty_env(monkeypatch):
    monkeypatch.setenv("DISCLOSURE_ROUTER_BACKUP_MODEL", "")
    chat = FakeChat(parsed=staff())
    async with decisions_http(503) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA)
    assert r.decision is None and not r.used_backup and not chat.calls


async def test_backup_also_failing_falls_back_safely():
    chat = FakeChat(raises=RuntimeError("also down"))
    async with decisions_http(503) as http:
        instr, state, r = await route(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA)
    assert r.used_backup and r.decision is None
    assert instr.fallback and instr.item == "alex_teaser_t1_formal_path"
    assert "alex_teaser_t2_staff_time" not in state.opened_items


async def test_backend_override_does_not_redirect_the_backup(monkeypatch):
    monkeypatch.setenv("DISCLOSURE_ROUTER_BACKEND", "decisions")
    chat = FakeChat(parsed=staff())
    async with decisions_http(503) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA)
    assert r.used_backup and r.backend == "chat" and chat.calls


# ---------------------------------------------------------------------------
# Turn log
# ---------------------------------------------------------------------------


def _records(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.disclosure_router.turns"]


async def test_turn_record_on_success(caplog):
    caplog.set_level(logging.INFO, logger="app.disclosure_router.turns")
    state = SessionState(opener_id="spec", opened_items=["alex_teaser_t1_formal_path"])
    async with decisions_http(200, ok_answers()) as http:
        await route(NAME, TURNS, state, http_client=http, model=LUNA, session_id="s-1")
    (rec,) = _records(caplog)
    assert rec["session_id"] == "s-1" and rec["scenario_id"] == "teaser_study_that_stalled"
    assert rec["turn"] == 1 and rec["opener_id"] == "spec"
    assert rec["backend"] == "decisions" and rec["move_type"] == "follow_up"
    assert rec["target_item"] == "alex_teaser_t2_staff_time"
    assert rec["fallback"] is False and rec["fallback_reason"] is None
    assert rec["newly_opened"] == ["alex_teaser_t2_staff_time"]
    assert rec["cached_tokens"] == 2100
    assert len(rec["probabilities"]["move_type"]) == 3  # top 3 only
    assert rec["probabilities"]["move_type"][0] == {"value": "follow_up", "p": 0.97}


async def test_turn_record_explains_fallback_after_failed_backup(caplog):
    caplog.set_level(logging.INFO, logger="app.disclosure_router.turns")
    chat = FakeChat(raises=RuntimeError("also down"))
    async with decisions_http(503) as http:
        await route(NAME, TURNS, SessionState(), http_client=http, client=chat, model=LUNA)
    (rec,) = _records(caplog)
    assert rec["fallback"] is True and rec["used_backup"] is True
    assert rec["fallback_reason"].startswith("api_error: RuntimeError")
    assert [a["error"][:20] for a in rec["attempts"]] == ["api_error: HTTP 503:", "api_error: RuntimeEr"]


async def test_turn_record_explains_low_confidence(caplog):
    caplog.set_level(logging.INFO, logger="app.disclosure_router.turns")
    low = ok_answers()
    low["answers"][0]["confidence"] = 0.3
    async with decisions_http(200, low) as http:
        await route(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    (rec,) = _records(caplog)
    assert rec["fallback"] is True and rec["fallback_reason"].startswith("low confidence")


async def test_turn_log_file_sink(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "turns.jsonl"
    monkeypatch.setenv("DISCLOSURE_ROUTER_LOG_PATH", str(path))
    async with decisions_http(200, ok_answers()) as http:
        for _ in range(2):
            await route(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    lines = path.read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["move_type"] == "follow_up"


async def test_unwritable_log_path_does_not_break_routing(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("DISCLOSURE_ROUTER_LOG_PATH", str(blocker / "turns.jsonl"))  # parent is a file
    async with decisions_http(200, ok_answers()) as http:
        instr, _, r = await route(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    assert r.error is None and instr.item == "alex_teaser_t2_staff_time"


# --- Why a call failed: CallTrace stages and the readable fallback line --------

from app.disclosure_router.classify import CallTrace  # noqa: E402
from app.disclosure_router.turn_log import failure_line  # noqa: E402


async def _feed(trace: CallTrace, *events: str) -> None:
    for e in events:
        await trace(e, {})


async def test_trace_on_a_cold_timeout_points_at_the_server_wait():
    t = CallTrace()
    await _feed(
        t,
        "connection.connect_tcp.started", "connection.connect_tcp.complete",
        "connection.start_tls.started", "connection.start_tls.complete",
        "http11.send_request_headers.started", "http11.send_request_body.complete",
        "http11.receive_response_headers.started",
    )
    d = t.summary()
    assert d["stage"] == "waiting_for_server"
    assert d["new_connection"] is True
    assert d["tcp_ms"] is not None and d["tls_ms"] is not None and d["server_ms"] is not None
    assert t.describe().startswith("while waiting_for_server (new connection")


async def test_trace_stuck_in_tls_and_reused_connection():
    t = CallTrace()
    await _feed(t, "connection.connect_tcp.started", "connection.connect_tcp.complete", "connection.start_tls.started")
    assert t.summary()["stage"] == "tls_handshake"

    reused = CallTrace()
    await _feed(reused, "http2.send_request_headers.started", "http2.receive_response_headers.started")
    d = reused.summary()
    assert d["new_connection"] is False and d["stage"] == "waiting_for_server" and d["tcp_ms"] is None

    assert CallTrace().summary()["stage"] == "before_request"


async def test_decisions_result_carries_request_id_and_processing_time():
    def handler(request):
        return httpx.Response(
            503,
            headers={"x-request-id": "req_abc", "openai-processing-ms": "42"},
            json={"error": {"message": "down"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, backup_model="")
    d = r.attempts[0]["diagnostics"]
    assert d["stage"] == "done" and d["status"] == 503
    assert d["request_id"] == "req_abc" and d["openai_processing_ms"] == 42


def test_failure_line_names_the_stage_and_timings():
    rec = {
        "fallback": True, "session_id": "s1", "turn": 1, "fallback_reason": "timeout while waiting_for_server",
        "attempts": [{
            "model": "gpt-6-luna", "latency_ms": 1201, "error": "timeout",
            "diagnostics": {"stage": "waiting_for_server", "new_connection": True, "tcp_ms": 30,
                            "tls_ms": 280, "server_ms": 860, "openai_processing_ms": None, "request_id": None},
        }],
    }
    line = failure_line(rec)
    assert "reason=timeout while waiting_for_server" in line
    assert "new_conn=True" in line and "tls_ms=280" in line and "server_ms=860" in line
    assert failure_line({"fallback": False}) is None


async def test_cleanup_after_cancellation_does_not_hide_the_stage():
    t = CallTrace()
    await _feed(t, "http11.receive_response_headers.started", "http11.response_closed.started",
                "http11.response_closed.complete", "connection.close.started")
    assert t.summary()["stage"] == "waiting_for_server"


async def test_a_failed_event_maps_to_its_stage():
    t = CallTrace()
    await _feed(t, "http11.receive_response_headers.started", "http11.receive_response_headers.failed")
    assert t.summary()["stage"] == "waiting_for_server"



# --- Keep-alive and warm-up ---------------------------------------------------

from app.disclosure_router import classify as classify_mod  # noqa: E402
from app.disclosure_router.classify import KEEPALIVE_S, router_warmup_enabled, warm_up  # noqa: E402


async def test_router_client_keeps_idle_connections_90_seconds(monkeypatch):
    monkeypatch.setattr(classify_mod, "_http", None)
    http = classify_mod._get_http()
    try:
        assert KEEPALIVE_S == 90
        assert http._transport._pool._keepalive_expiry == KEEPALIVE_S
    finally:
        await http.aclose()
        monkeypatch.setattr(classify_mod, "_http", None)


async def test_warm_up_makes_one_decisions_call_and_reports_it():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=ok_answers())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        r = await warm_up(NAME, TURNS, SessionState(), http_client=http)
    assert len(seen) == 1 and seen[0]["prompt_cache_key"].startswith("disclosure-router-")
    assert r is not None and r.error is None and r.backend == "decisions"


async def test_warm_up_never_raises_and_skips_chat_models():
    async with decisions_http(status=503) as http:
        r = await warm_up(NAME, TURNS, SessionState(), http_client=http)
    assert r is not None and r.error.startswith("api_error: HTTP 503")
    assert await warm_up(NAME, TURNS, SessionState(), model="gpt-5.4-mini") is None


def test_warm_up_switch(monkeypatch):
    monkeypatch.delenv("DISCLOSURE_ROUTER_WARMUP", raising=False)
    assert router_warmup_enabled()
    for off in ("0", "false", "off"):
        monkeypatch.setenv("DISCLOSURE_ROUTER_WARMUP", off)
        assert not router_warmup_enabled()
