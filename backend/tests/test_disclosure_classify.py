"""Disclosure router classifier. Uses a fake OpenAI client; the one live test is
skipped unless RUN_LLM_EVALS=1 (it costs money)."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from app.disclosure_router.classify import classify, route
from app.disclosure_router.schema import Length, Openness, SessionState, Turn, decision_model_for, load_map

NAME = "alex_teaser"
CHAT = "gpt-5.4-mini"  # any non-Decisions model selects the chat backend
Decision = decision_model_for(load_map(NAME))
OPENER = Turn(
    role="persona",
    text="Hi, come on in. I've got about five minutes before I head over to a flooding "
    "coordination meeting with Public Works, so let's make good use of it. What would you like to know?",
)


@pytest.fixture(autouse=True)
def _no_real_backup(monkeypatch):
    # Without this, a mocked primary failure would fall through to the real
    # backup model. Backup behavior is tested in test_disclosure_reliability.py.
    monkeypatch.setenv("DISCLOSURE_ROUTER_BACKUP_MODEL", "")
    monkeypatch.delenv("DISCLOSURE_ROUTER_LOG_PATH", raising=False)


def _completion(parsed=None, refusal=None, cached=0):
    message = SimpleNamespace(parsed=parsed, refusal=refusal)
    usage = SimpleNamespace(
        prompt_tokens=2300, completion_tokens=60, prompt_tokens_details=SimpleNamespace(cached_tokens=cached)
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


class FakeClient:
    """Mimics AsyncOpenAI.chat.completions.parse."""

    def __init__(self, result=None, raises=None, delay=0.0):
        self.calls = []
        self._result, self._raises, self._delay = result, raises, delay
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self._parse))

    async def _parse(self, **kwargs):
        self.calls.append(kwargs)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._raises:
            raise self._raises
        return self._result


def staff_decision():
    return Decision(
        move_type="follow_up",
        target_item="alex_teaser_t2_staff_time",
        picked_up_cue=True,
        confidence=0.92,
        rationale="Picked up the Public Works meeting.",
    )


TURNS = [OPENER, Turn(role="student", text="You mentioned Public Works. How much of your week goes to that?")]


async def test_classify_success_passes_strict_schema_and_reads_usage():
    client = FakeClient(_completion(parsed=staff_decision(), cached=2048))
    result = await classify(NAME, TURNS, SessionState(), client=client, model="test-model")

    assert result.error is None
    assert result.decision.item_id == "alex_teaser_t2_staff_time"
    assert result.cached_tokens == 2048 and result.input_tokens == 2300
    call = client.calls[0]
    assert call["model"] == "test-model"
    assert call["temperature"] == 0
    assert "reasoning_effort" not in call
    assert call["response_format"] is Decision
    assert call["messages"][0]["role"] == "system"


async def test_timeout_returns_none_quickly():
    client = FakeClient(_completion(parsed=staff_decision()), delay=2.0)
    result = await classify(NAME, TURNS, SessionState(), client=client, model=CHAT, timeout_ms=50)
    assert result.decision is None
    assert result.error == "timeout"
    assert result.latency_ms < 500


async def test_api_error_returns_none():
    client = FakeClient(raises=RuntimeError("rate limited"))
    result = await classify(NAME, TURNS, SessionState(), client=client, model=CHAT)
    assert result.decision is None
    assert result.error.startswith("api_error: RuntimeError")


async def test_refusal_and_unparsed_return_none():
    refused = await classify(NAME, TURNS, SessionState(), client=FakeClient(_completion(refusal="no")), model=CHAT)
    assert refused.decision is None and refused.error == "refusal"
    unparsed = await classify(NAME, TURNS, SessionState(), client=FakeClient(_completion(parsed=None)), model=CHAT)
    assert unparsed.decision is None and unparsed.error == "unparsed"


async def test_bad_input_is_a_caller_bug_and_raises():
    with pytest.raises(ValueError):
        await classify(NAME, [OPENER], SessionState(), client=FakeClient())


async def test_route_applies_policy_on_success():
    client = FakeClient(_completion(parsed=staff_decision()))
    instr, state, result = await route(NAME, TURNS, SessionState(), client=client, model=CHAT)
    assert instr.item == "alex_teaser_t2_staff_time"
    assert instr.length is Length.extended
    assert not instr.fallback
    assert state.opened_items == ["alex_teaser_t2_staff_time"]


async def test_route_falls_back_when_router_fails():
    client = FakeClient(raises=RuntimeError("down"))
    instr, state, result = await route(NAME, TURNS, SessionState(), client=client, model=CHAT)
    assert instr.fallback
    assert instr.openness is Openness.tier1
    assert "alex_teaser_t2_staff_time" not in state.opened_items


# ---------------------------------------------------------------------------
# Live smoke test (real API). RUN_LLM_EVALS=1 uv run pytest tests/test_disclosure_classify.py -s
# ---------------------------------------------------------------------------

LIVE_CASES = [
    ("Hi Alex, I'm a researcher. Why hasn't the 2018 plan been built?", "general"),
    ("Is the council blocking it?", "blame"),
    ("You mentioned a meeting with Public Works. How much of your week goes to that kind of work?", "follow_up"),
    ("So should they build it or not?", "verdict"),
    ("What makes a project like this easier or harder to get through the council?", "targeted"),
]


@pytest.mark.llm
@pytest.mark.skipif(os.environ.get("RUN_LLM_EVALS") != "1", reason="set RUN_LLM_EVALS=1 to call the API")
@pytest.mark.parametrize("model", ["gpt-6-luna", CHAT])
@pytest.mark.parametrize("text,expected_move", LIVE_CASES)
async def test_live_labels(text, expected_move, model):
    from openai import AsyncOpenAI

    from app.config import settings

    # Own clients per test: pytest-asyncio gives each test a fresh event loop, and a
    # shared client's connection pool would still be bound to the previous one.
    async with AsyncOpenAI(api_key=settings.openai_api_key, max_retries=0) as client, httpx.AsyncClient(
        headers={"Authorization": f"Bearer {settings.openai_api_key}"}
    ) as http:
        turns = [OPENER, Turn(role="student", text=text)]
        instr, _, result = await route(
            NAME, turns, SessionState(), client=client, http_client=http, model=model, timeout_ms=5000
        )
    print(f"\n{result.backend}:{result.model} {result.latency_ms}ms cached={result.cached_tokens} -> "
          f"{result.decision and result.decision.move_type.value}/{result.decision and result.decision.item_id}")
    assert result.error is None, result.error
    assert result.decision.move_type.value == expected_move


# ---------------------------------------------------------------------------
# Decisions backend (POST /v1/decisions), with a mocked HTTP transport
# ---------------------------------------------------------------------------

LUNA = "gpt-6-luna"


def _answers(move="follow_up", move_conf=0.95, item="alex_teaser_t2_staff_time", item_conf=0.9, cue_p=0.8):
    return {
        "model": LUNA,
        "answers": [
            {"type": "choice", "name": "move_type", "choice": move, "confidence": move_conf,
             "probabilities": [{"value": move, "probability": move_conf}]},
            {"type": "choice", "name": "target_item", "choice": item, "confidence": item_conf,
             "probabilities": [{"value": item, "probability": item_conf}]},
            {"type": "predicate", "name": "picked_up_cue", "probability": cue_p},
        ],
        "usage": {"input_tokens": 2735, "input_tokens_details": {"cached_tokens": 2158}, "output_tokens": 0},
    }


def _http(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _json_handler(payload, status=200, seen=None, delay=0.0):
    async def handler(request: httpx.Request):
        if seen is not None:
            seen.append(json.loads(request.content))
        if delay:
            await asyncio.sleep(delay)
        return httpx.Response(status, json=payload)

    return handler


async def test_default_model_uses_decisions_backend():
    seen = []
    async with _http(_json_handler(_answers(), seen=seen)) as http:
        result = await classify(NAME, TURNS, SessionState(), http_client=http)
    assert result.backend == "decisions" and result.model == LUNA
    assert result.error is None
    body = seen[0]
    assert body["model"] == LUNA
    assert [q["name"] for q in body["questions"]] == ["move_type", "target_item", "picked_up_cue"]
    assert body["input"][0]["role"] == "developer"
    assert body["prompt_cache_key"].startswith("disclosure-router-")


async def test_decisions_answers_map_to_router_decision():
    async with _http(_json_handler(_answers())) as http:
        result = await classify(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    d = result.decision
    assert d.move_type.value == "follow_up"
    assert d.item_id == "alex_teaser_t2_staff_time"
    assert d.picked_up_cue is True
    assert d.confidence == pytest.approx(0.95)
    assert result.cached_tokens == 2158
    assert "move_type" in result.probabilities


async def test_decisions_unsure_topic_becomes_none_not_fallback():
    # Low topic confidence drops the topic; a confident follow-up then continues the last topic.
    state = SessionState(opened_items=["alex_teaser_t1_formal_path"], last_item="alex_teaser_t1_formal_path")
    async with _http(_json_handler(_answers(item="alex_teaser_t2_approval_appetite", item_conf=0.47))) as http:
        instr, _, result = await route(NAME, TURNS, state, http_client=http, model=LUNA)
    assert result.decision.item_id is None
    assert not instr.fallback
    assert instr.item == "alex_teaser_t1_formal_path"


async def test_decisions_blame_with_unsure_topic_still_procedural():
    async with _http(_json_handler(_answers(move="blame", item="none", item_conf=0.16))) as http:
        instr, _, _ = await route(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    assert not instr.fallback
    assert instr.openness.value == "procedural"


async def test_decisions_low_move_confidence_falls_back():
    async with _http(_json_handler(_answers(move="paraphrase", move_conf=0.4,
                                            item="alex_teaser_t3_false_permanence"))) as http:
        instr, state, _ = await route(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    assert instr.fallback
    assert "alex_teaser_t3_false_permanence" not in state.opened_items


async def test_decisions_refusal_and_missing_answer():
    refusal = _answers()
    refusal["answers"][0] = {"type": "refusal", "name": "move_type"}
    async with _http(_json_handler(refusal)) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    assert r.decision is None and r.error == "refusal"

    missing = _answers()
    missing["answers"] = missing["answers"][:2]
    async with _http(_json_handler(missing)) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    assert r.decision is None and r.error == "missing_answer"


async def test_decisions_unknown_choice_is_unparsed():
    async with _http(_json_handler(_answers(move="shouting"))) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    assert r.decision is None and r.error.startswith("unparsed")


async def test_decisions_http_error_falls_back():
    async with _http(_json_handler({"error": {"message": "rate limited"}}, status=429)) as http:
        instr, _, r = await route(NAME, TURNS, SessionState(), http_client=http, model=LUNA)
    assert r.decision is None and r.error.startswith("api_error: HTTP 429")
    assert instr.fallback


async def test_decisions_timeout():
    async with _http(_json_handler(_answers(), delay=2.0)) as http:
        r = await classify(NAME, TURNS, SessionState(), http_client=http, model=LUNA, timeout_ms=50)
    assert r.decision is None and r.error == "timeout"
    assert r.latency_ms < 500


async def test_backend_override(monkeypatch):
    monkeypatch.setenv("DISCLOSURE_ROUTER_BACKEND", "chat")
    client = FakeClient(_completion(parsed=staff_decision()))
    r = await classify(NAME, TURNS, SessionState(), client=client, model=LUNA)
    assert r.backend == "chat" and client.calls
