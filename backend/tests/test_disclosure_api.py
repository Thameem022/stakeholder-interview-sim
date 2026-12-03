"""Disclosure router voice wiring: token gating and POST /api/realtime/route.

Uses the real test database (like test_trial.py) and stubs both OpenAI calls:
the realtime mint is captured and refused, and the router's model call is
replaced so no API is hit.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import get_settings
from app.disclosure_router import classify as classify_mod
from app.disclosure_router.classify import ClassifyResult
from app.disclosure_router.persona import GUIDANCE_PREFIX, load_persona
from app.disclosure_router.schema import decision_model_for, load_map
from tests.db import scalar, sql

NAME = "alex_teaser"
Decision = decision_model_for(load_map(NAME))
_created: list[str] = []


@pytest.fixture
def trial_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "trial_enabled", True)
    # Explicitly off: a developer's .env may turn the router on.
    monkeypatch.setattr(get_settings(), "disclosure_router_enabled", False)
    yield
    for uid in _created:
        sql("DELETE FROM interview_sessions WHERE user_id = %s", (uid,))
        sql("DELETE FROM users WHERE id = %s AND is_trial", (uid,))
    _created.clear()


@pytest.fixture
def routing_on(monkeypatch, trial_on):
    monkeypatch.setattr(get_settings(), "disclosure_router_enabled", True)
    # The teaser is a 5-minute interview; a local .env may set a shorter cap.
    monkeypatch.setattr(get_settings(), "trial_interview_minutes", 5)
    monkeypatch.delenv("DISCLOSURE_ROUTER_LOG_PATH", raising=False)
    # No real warm-up calls in tests; test_mint_starts_the_router_warm_up covers it.
    monkeypatch.setenv("DISCLOSURE_ROUTER_WARMUP", "0")


@pytest.fixture
def sent_session(monkeypatch):
    """Capture the realtime session config mint_token sends, then fail the mint."""
    seen: list[dict] = []

    async def _capture(self, url, **kwargs):
        seen.append(kwargs["json"]["session"])
        raise httpx.ConnectError("blocked in tests")

    monkeypatch.setattr(httpx.AsyncClient, "post", _capture)
    return seen


@pytest.fixture
def router_says(monkeypatch):
    """Replace the router's model call with a fixed label (or a failure)."""
    calls: list[dict] = []
    box: dict = {"decision": None, "error": None}

    async def _fake_attempt(name, turns, state, model, timeout_s, client, http_client, backend=None):
        calls.append({"turns": [(t.role, t.text) for t in turns], "state": state.model_dump()})
        return ClassifyResult(
            decision=box["decision"], model="fake", backend="decisions", latency_ms=5, error=box["error"]
        )

    monkeypatch.setattr(classify_mod, "_attempt", _fake_attempt)

    def set_label(move, item="none", conf=0.95, cue=False):
        box["decision"] = Decision(move_type=move, target_item=item, picked_up_cue=cue,
                                   confidence=conf, rationale="test")
        box["error"] = None

    def set_failure(error="api_error: HTTP 503"):
        box["decision"], box["error"] = None, error

    return SimpleNamespace(calls=calls, label=set_label, fail=set_failure)


def _start_guest(client) -> str:
    client.cookies.clear()
    r = client.post("/api/trial/start")
    assert r.status_code == 200, r.text
    uid = r.json()["user"]["id"]
    _created.append(uid)
    return uid


def _session_for(uid: str) -> str:
    return scalar(
        "SELECT id::text FROM interview_sessions WHERE user_id = %s ORDER BY started_at DESC LIMIT 1", (uid,)
    )


def _state(sid: str) -> dict:
    raw = scalar("SELECT metadata->'disclosure_router' FROM interview_sessions WHERE id = %s", (sid,))
    return raw if isinstance(raw, dict) else json.loads(raw)


def _save_transcript(sid: str, turns: list[tuple[str, str]]) -> None:
    payload = json.dumps([{"role": r, "text": t, "timestamp": "2026-12-02T00:00:00Z"} for r, t in turns])
    sql("UPDATE interview_sessions SET transcript = %s::jsonb WHERE id = %s", (payload, sid))


# ---------------------------------------------------------------------------
# Token gating
# ---------------------------------------------------------------------------


def test_flag_off_keeps_the_existing_trial_config(client, trial_on, sent_session):
    uid = _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    cfg = sent_session[0]
    assert "TRIAL SESSION: RELOCATION AND THE THRESHOLD GAP" in cfg["instructions"]
    assert cfg["tools"]
    assert cfg["audio"]["input"]["turn_detection"]["create_response"] is True
    assert scalar(
        "SELECT metadata ? 'disclosure_router' FROM interview_sessions WHERE user_id = %s", (uid,)
    ) is False


def test_flag_on_gives_guests_the_routed_teaser(client, routing_on, sent_session):
    uid = _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    cfg = sent_session[0]
    assert "TEASER SESSION: THE STUDY THAT STALLED" in cfg["instructions"]
    assert "THRESHOLD GAP" not in cfg["instructions"]
    assert "tools" not in cfg and "tool_choice" not in cfg
    assert cfg["audio"]["input"]["turn_detection"]["create_response"] is False

    stored = _state(_session_for(uid))
    assert stored["scenario"] == NAME
    assert stored["state"]["opener_id"] in {o.id for o in load_persona(NAME).openers}
    assert stored["state"]["turn"] == 0


def test_flag_on_does_not_touch_students(logged_in_client, routing_on, sent_session):
    client, uid = logged_in_client
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    cfg = sent_session[0]
    assert "TEASER SESSION" not in cfg["instructions"]
    assert cfg["tools"]
    assert cfg["audio"]["input"]["turn_detection"]["create_response"] is True


def test_token_response_carries_routing_and_opener(client, routing_on, monkeypatch):
    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"value": "ek_test"}

    async def _ok(self, url, **kwargs):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "post", _ok)
    _start_guest(client)
    body = client.post("/api/realtime/token", json={"persona_id": "alex_martinez"}).json()
    assert body["routing"] is True
    assert body["opener_guidance"].startswith(GUIDANCE_PREFIX)
    # The opener is a greeting; the meeting comes up in the small talk.
    assert "Public Works" not in body["opener_guidance"]


def test_students_token_has_no_routing(logged_in_client, routing_on, monkeypatch):
    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"value": "ek_test"}

    async def _ok(self, url, **kwargs):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "post", _ok)
    client, _ = logged_in_client
    body = client.post("/api/realtime/token", json={"persona_id": "alex_martinez"}).json()
    assert body["routing"] is False and body["opener_guidance"] is None


# ---------------------------------------------------------------------------
# POST /api/realtime/route
# ---------------------------------------------------------------------------


def _routed_session(client, sent_session) -> tuple[str, str]:
    uid = _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    return uid, _session_for(uid)


def test_route_returns_guidance_and_saves_state(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    opener_id = _state(sid)["state"]["opener_id"]
    _save_transcript(sid, [("assistant", "Hi, come on in... coordination meeting with Public Works...")])
    router_says.label("follow_up", "alex_teaser_t2_staff_time", cue=True)

    r = client.post("/api/realtime/route", json={"session_id": sid, "text": "You mentioned Public Works?"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["guidance"].startswith(GUIDANCE_PREFIX)
    assert "same people doing both" in body["guidance"]
    assert body["fallback"] is False and body["wrap_up"] is False and body["turn"] == 1

    state = _state(sid)["state"]
    assert state["opened_items"] == ["alex_teaser_t2_staff_time"]
    assert state["opener_id"] == opener_id and state["turn"] == 1

    # The router saw the saved opener followed by the new student text.
    assert router_says.calls[0]["turns"] == [
        ("persona", "Hi, come on in... coordination meeting with Public Works..."),
        ("student", "You mentioned Public Works?"),
    ]


def test_route_does_not_duplicate_an_already_saved_student_turn(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    _save_transcript(sid, [("assistant", "Hi."), ("user", "Why hasn't it been built?")])
    router_says.label("general", "alex_teaser_t1_formal_path")
    client.post("/api/realtime/route", json={"session_id": sid, "text": "Why hasn't it been built?"})
    assert router_says.calls[0]["turns"] == [("persona", "Hi."), ("student", "Why hasn't it been built?")]


def test_route_state_carries_across_turns(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    router_says.label("targeted", "alex_teaser_t2_staff_time")
    client.post("/api/realtime/route", json={"session_id": sid, "text": "Who does this work?"})
    router_says.label("follow_up", "none")
    body = client.post("/api/realtime/route", json={"session_id": sid, "text": "Say more?"}).json()
    # A follow-up with no topic continues the last one, which only works if state was saved.
    assert "same people doing both" in body["guidance"]
    assert _state(sid)["state"]["turn"] == 2


def test_route_falls_back_when_router_fails(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    router_says.fail()
    body = client.post("/api/realtime/route", json={"session_id": sid, "text": "Who does the work?"}).json()
    assert body["fallback"] is True
    # Conditional: the router did not say what was asked, so nothing is recited unprompted.
    assert "Respond only to what the student actually said" in body["guidance"]
    assert "do not volunteer the reasons" in body["guidance"]
    assert _state(sid)["state"]["opened_items"] == []


def test_route_adds_wrap_up_after_4_30(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    sql("UPDATE interview_sessions SET started_at = now() - interval '275 seconds' WHERE id = %s", (sid,))
    router_says.label("general", "alex_teaser_t1_formal_path")
    body = client.post("/api/realtime/route", json={"session_id": sid, "text": "Why?"}).json()
    assert body["wrap_up"] is True
    assert "head out in a minute" in body["guidance"]


def test_route_refused_after_the_trial_cap(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    sql("UPDATE interview_sessions SET started_at = now() - interval '11 minutes' WHERE id = %s", (sid,))
    r = client.post("/api/realtime/route", json={"session_id": sid, "text": "one more"})
    assert r.status_code == 410
    assert not router_says.calls


def test_route_is_404_when_flag_off(client, trial_on, sent_session, router_says):
    uid = _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    r = client.post("/api/realtime/route", json={"session_id": _session_for(uid), "text": "hi"})
    assert r.status_code == 404


def test_route_is_404_for_students(logged_in_client, routing_on, router_says):
    client, uid = logged_in_client
    sid = scalar(
        """
        INSERT INTO interview_sessions (id, user_id, persona_id, voice_id, started_at, transcript)
        VALUES (gen_random_uuid(), %s, 'alex_martinez', 'sage', now(), '[]'::jsonb)
        RETURNING id::text
        """,
        (uid,),
    )
    r = client.post("/api/realtime/route", json={"session_id": sid, "text": "hi"})
    assert r.status_code == 404


def test_route_cannot_touch_another_guests_session(client, routing_on, sent_session, router_says):
    _, other_sid = _routed_session(client, sent_session)
    _start_guest(client)  # a different guest, new cookies
    r = client.post("/api/realtime/route", json={"session_id": other_sid, "text": "hi"})
    assert r.status_code == 404
    assert _state(other_sid)["state"]["turn"] == 0


def test_route_409_when_session_was_minted_without_routing(client, trial_on, sent_session, router_says, monkeypatch):
    uid = _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})  # flag still off
    monkeypatch.setattr(get_settings(), "disclosure_router_enabled", True)
    r = client.post("/api/realtime/route", json={"session_id": _session_for(uid), "text": "hi"})
    assert r.status_code == 409


def test_route_validates_input(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    assert client.post("/api/realtime/route", json={"session_id": "nope", "text": "hi"}).status_code == 400
    assert client.post("/api/realtime/route", json={"session_id": sid, "text": "   "}).status_code == 400


# ---------------------------------------------------------------------------
# Warm-up at token mint
# ---------------------------------------------------------------------------


def test_mint_starts_the_router_warm_up_with_the_opener(client, routing_on, sent_session, monkeypatch):
    from app.disclosure_router import api as api_mod

    monkeypatch.setenv("DISCLOSURE_ROUTER_WARMUP", "1")
    calls = []

    async def _fake_warm_up(name, turns, state, **kw):
        calls.append((name, [(t.role, t.text) for t in turns], state.opener_id))

    monkeypatch.setattr(api_mod, "warm_up", _fake_warm_up)
    uid = _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})

    opener_id = _state(_session_for(uid))["state"]["opener_id"]
    opener = load_persona(NAME).opener(opener_id)
    assert calls == [(NAME, [("persona", opener.text), ("student", "Hello.")], opener_id)]


def test_warm_up_can_be_turned_off(client, routing_on, sent_session, monkeypatch):
    from app.disclosure_router import api as api_mod

    calls = []

    async def _fake_warm_up(*a, **kw):
        calls.append(a)

    monkeypatch.setattr(api_mod, "warm_up", _fake_warm_up)  # DISCLOSURE_ROUTER_WARMUP=0 from routing_on
    _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    assert calls == []


def test_flag_off_mint_does_not_warm_up(client, trial_on, sent_session, monkeypatch):
    from app.disclosure_router import api as api_mod

    monkeypatch.setenv("DISCLOSURE_ROUTER_WARMUP", "1")
    calls = []

    async def _fake_warm_up(*a, **kw):
        calls.append(a)

    monkeypatch.setattr(api_mod, "warm_up", _fake_warm_up)
    _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    assert calls == []


# ---------------------------------------------------------------------------
# Interview length: with routing on, the teaser config sets it (5:00)
# ---------------------------------------------------------------------------


def test_routed_trial_lasts_five_minutes_whatever_the_env_says(client, routing_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "trial_interview_minutes", 2)  # e.g. a stale .env
    client.cookies.clear()
    body = client.post("/api/trial/start").json()
    _created.append(body["user"]["id"])
    assert body["interview_minutes"] == 5


def test_routed_trial_cap_follows_the_teaser_config(client, routing_on, sent_session, router_says, monkeypatch):
    monkeypatch.setattr(get_settings(), "trial_interview_minutes", 2)
    _, sid = _routed_session(client, sent_session)
    router_says.label("general", "alex_teaser_t1_formal_path")
    # 4:35 in: past a 2-minute env cap, inside the teaser's 5:00 (+30 s grace), and past the 4:30 wrap-up.
    sql("UPDATE interview_sessions SET started_at = now() - interval '275 seconds' WHERE id = %s", (sid,))
    r = client.post("/api/realtime/route", json={"session_id": sid, "text": "Why?"})
    assert r.status_code == 200 and r.json()["wrap_up"] is True
    # Past 5:30: refused.
    sql("UPDATE interview_sessions SET started_at = now() - interval '335 seconds' WHERE id = %s", (sid,))
    assert client.post("/api/realtime/route", json={"session_id": sid, "text": "And?"}).status_code == 410


def test_mint_opens_with_a_greeting(client, routing_on, sent_session, monkeypatch):
    monkeypatch.delenv("DISCLOSURE_ROUTER_OPENER", raising=False)
    uid = _start_guest(client)
    client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    state = _state(_session_for(uid))["state"]
    assert state["opener_id"] in {o.id for o in load_persona(NAME).openers}
    assert state["cue_said"] is False


def test_public_works_comes_up_in_the_small_talk_then_never_again(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    router_says.label("small_talk")
    first = client.post("/api/realtime/route", json={"session_id": sid, "text": "Hi, good thanks, how are you?"}).json()
    assert "Public Works" not in first["guidance"] and "small talk" in first["guidance"]
    second = client.post("/api/realtime/route", json={"session_id": sid, "text": "I'm a researcher on the flood team."}).json()
    assert "coordination meeting with Public Works" in second["guidance"]
    assert _state(sid)["state"]["cue_said"] is True
    third = client.post("/api/realtime/route", json={"session_id": sid, "text": "Why hasn't the plan moved?"}).json()
    assert "Public Works" not in third["guidance"] and "small talk" not in third["guidance"]


def test_a_late_first_turn_gets_the_cue_straight_away(client, routing_on, sent_session, router_says):
    _, sid = _routed_session(client, sent_session)
    sql("UPDATE interview_sessions SET started_at = now() - interval '25 seconds' WHERE id = %s", (sid,))
    router_says.label("small_talk")
    g = client.post("/api/realtime/route", json={"session_id": sid, "text": "Hello!"}).json()["guidance"]
    assert "coordination meeting with Public Works" in g


# ---------------------------------------------------------------------------
# Scoring a routed session uses the teaser key (SIC and IQR)
# ---------------------------------------------------------------------------


class _FakeIQR:
    seen: list = []

    def __init__(self, *a, **k):
        self.prompt_version = "test"
        self.last_model_used = "fake"

    async def evaluate(self, transcript, config=None):
        _FakeIQR.seen.append(dict(transcript.metadata))
        return SimpleNamespace(model_dump=lambda: {"metadata": {}, "dimensions": [], "overall_score": 5.0,
                                                   "skill_label": "x", "moments": []})


def _patch_scorers(monkeypatch):
    from app.evaluation import iqr_scorer, sic_scorer

    sic_calls = []

    async def fake_sic(self, persona_id, turns, config=None, scenario_id=None):
        sic_calls.append(scenario_id)
        return [{"tier": 1, "items": [{"chunk_id": "x", "display_label": "The formal path"}]}]

    _FakeIQR.seen = []
    monkeypatch.setattr(iqr_scorer, "IQRScorer", _FakeIQR)
    monkeypatch.setattr(sic_scorer.SICScorer, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(sic_scorer.SICScorer, "prompt_version", "test", raising=False)
    monkeypatch.setattr(sic_scorer.SICScorer, "last_model_used", "fake", raising=False)
    monkeypatch.setattr(sic_scorer.SICScorer, "evaluate", fake_sic)
    return sic_calls


def test_scoring_a_routed_session_uses_the_teaser_key(client, routing_on, sent_session, monkeypatch):
    _, sid = _routed_session(client, sent_session)
    _save_transcript(sid, [("assistant", "Hi."), ("user", "Why hasn't it been built?")])
    sic_calls = _patch_scorers(monkeypatch)

    r = client.post(f"/api/eval/iqr?session_id={sid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["report_variant"] == "teaser" and body["scenario_id"] == "teaser_study_that_stalled"
    assert sic_calls == ["teaser_study_that_stalled"]
    assert _FakeIQR.seen[0]["scenario_id"] == "teaser_study_that_stalled"
    stored = scalar(
        "SELECT scorer_metadata->>'scenario_id' FROM session_evaluations WHERE session_id = %s", (sid,)
    )
    assert stored == "teaser_study_that_stalled"


def test_scoring_a_student_session_keeps_the_full_key(logged_in_client, routing_on, monkeypatch, owned_session):
    client, uid = logged_in_client
    sid = owned_session(uid, transcript='[{"role":"user","text":"hi","timestamp":"t"}]')
    sic_calls = _patch_scorers(monkeypatch)
    body = client.post(f"/api/eval/iqr?session_id={sid}").json()
    assert sic_calls == [None]
    assert "report_variant" not in body and "scenario_id" not in body


# ---------------------------------------------------------------------------
# Briefing and guide copy
# ---------------------------------------------------------------------------


def _briefing(client) -> dict:
    client.cookies.clear()
    body = client.post("/api/trial/start").json()
    _created.append(body["user"]["id"])
    return body["briefing"]


def test_flag_on_serves_the_teaser_briefing_and_guide(client, routing_on):
    b = _briefing(client)
    assert b["variant"] == "teaser"
    assert b["goal"] == "Find out what has happened between the study's recommendations and action, and why."
    assert [s["label"] for s in b["sections"]] == ["The situation", "The study", "Your role"]
    # The old goal named Alex's private view and the techniques; neither is sent.
    raw = json.dumps(b).lower()
    assert "threshold" not in raw and "tips" not in b and "target_label" not in b
    g = b["guide"]
    assert g["title"] == "Alex is ready for you"
    assert [i["lead"] for i in g["how_it_works"]] == [
        "It's a voice conversation.",
        "Open as you would with a real stakeholder.",
        "You have five minutes.",
        "Then you get feedback.",
    ]
    assert g["notice"] == "Your conversation is transcribed to generate your feedback."


def test_flag_off_keeps_the_original_briefing(client, trial_on):
    b = _briefing(client)
    assert "variant" not in b and b["target_label"] == "Threshold Gap" and b["tips"]


# ---------------------------------------------------------------------------
# Try again: a second attempt, with its own five minutes, and the progress view
# ---------------------------------------------------------------------------


def _spoke(sid: str, minutes_ago: int = 0) -> None:
    _save_transcript(sid, [("assistant", "Hi."), ("user", "Why hasn't it been built?")])
    sql("UPDATE interview_sessions SET started_at = now() - make_interval(mins => %s) WHERE id = %s", (minutes_ago, sid))


def _mint(client) -> int:
    return client.post("/api/realtime/token", json={"persona_id": "alex_martinez"}).status_code


def test_retry_gets_a_second_attempt_with_its_own_clock(client, routing_on, sent_session, router_says):
    uid, first = _routed_session(client, sent_session)
    _spoke(first, minutes_ago=12)  # long past the first attempt's 5:30
    assert _mint(client) != 409
    second = _session_for(uid)
    assert second != first
    router_says.label("general")
    r = client.post("/api/realtime/route", json={"session_id": second, "text": "Why hasn't it moved?"})
    assert r.status_code == 200, r.text  # timed from the second attempt, not the first


def test_no_third_attempt(client, routing_on, sent_session):
    uid, first = _routed_session(client, sent_session)
    _spoke(first, minutes_ago=12)
    _mint(client)
    _spoke(_session_for(uid), minutes_ago=6)
    r = client.post("/api/realtime/token", json={"persona_id": "alex_martinez"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "trial_used"


def test_a_call_that_never_got_going_is_not_an_attempt(client, routing_on, sent_session):
    uid, first = _routed_session(client, sent_session)  # minted, nothing said
    _mint(client)
    _spoke(_session_for(uid))
    assert _mint(client) != 409  # attempt 2 of 2 (4th mint, within the spares)


def test_starting_a_retry_keeps_the_guest_signed_in(client, routing_on, sent_session):
    uid, first = _routed_session(client, sent_session)
    sql("UPDATE auth_sessions SET expires_at = now() + interval '1 minute' WHERE user_id = %s", (uid,))
    _spoke(first, minutes_ago=6)
    _mint(client)
    left = scalar("SELECT extract(epoch FROM max(expires_at) - now()) FROM auth_sessions WHERE user_id = %s", (uid,))
    assert left > 15 * 60


def test_guest_with_an_attempt_left_gets_their_trial_back(client, routing_on, sent_session):
    uid, first = _routed_session(client, sent_session)
    _spoke(first, minutes_ago=6)
    r = client.post("/api/trial/start")
    assert r.status_code == 200 and r.json()["user"]["id"] == uid
    _mint(client)
    _spoke(_session_for(uid))
    assert client.post("/api/trial/start").status_code == 409


def test_flag_off_trial_is_still_one_interview(client, trial_on, owned_session):
    uid = _start_guest(client)
    sid = owned_session(uid, transcript='[{"role":"user","text":"hi","timestamp":"t"}]')
    assert sid
    assert client.post("/api/trial/start").status_code == 409


def _evaluated(sid: str, found: list[str]) -> None:
    from app.evaluation.sic_key_files import load_scenario_key

    items = [
        {"chunk_id": i["chunk_id"], "display_label": i["display_label"], "type": i["type"],
         "elicited": i["chunk_id"] in found, "earned_mode": "earned" if i["chunk_id"] in found else None,
         "credit_mode": "explicit" if i["chunk_id"] in found else None, "fact_summary": "x"}
        for i in load_scenario_key("alex_martinez", "teaser_study_that_stalled")["sic_catalog"]
    ]
    ev = {"report_variant": "teaser", "insight_coverage": [{"tier": 1, "items": items}]}
    sql("INSERT INTO session_evaluations (session_id, evaluation, scorer_metadata) VALUES (%s, %s::jsonb, '{}'::jsonb)",
        (sid, json.dumps(ev)))


def test_progress_lists_attempts_in_order(client, routing_on, sent_session):
    uid, first = _routed_session(client, sent_session)
    _spoke(first, minutes_ago=8)
    _evaluated(first, ["alex_teaser_t1_formal_path"])
    _mint(client)
    second = _session_for(uid)
    _spoke(second)
    _evaluated(second, ["alex_teaser_t1_formal_path", "alex_teaser_t2_staff_time"])

    p = client.get("/api/trial/progress").json()
    assert p["max_attempts"] == 2 and p["attempts_used"] == 2 and p["attempts_left"] == 0
    assert [a["session_id"] for a in p["attempts"]] == [first, second]
    assert len(p["attempts"][1]["items"]) == 4
    elicited = [i["chunk_id"] for i in p["attempts"][1]["items"] if i["elicited"]]
    assert elicited == ["alex_teaser_t1_formal_path", "alex_teaser_t2_staff_time"]
    assert "fact_summary" not in p["attempts"][0]["items"][0]


def test_progress_is_404_off_the_teaser(client, trial_on):
    _start_guest(client)
    assert client.get("/api/trial/progress").status_code == 404


def test_progress_is_404_for_students(logged_in_client, routing_on):
    c, _ = logged_in_client
    assert c.get("/api/trial/progress").status_code == 404
