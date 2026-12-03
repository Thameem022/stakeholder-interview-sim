"""Text harness: talk to router + policy + text Alex, or replay scripted interviews.

Interactive (you type as the student):
    uv run python -m app.disclosure_router.harness

Replay the spec's scripted transcripts and check the expected behavior:
    uv run python -m app.disclosure_router.harness --script all
    uv run python -m app.disclosure_router.harness --script 3_listener

Each student turn runs exactly what the voice wiring will run:
    route() -> policy instruction -> turn_guidance() -> Alex replies.
Voice Alex will be the Realtime model; here a text chat model stands in for it
(--alex-model), so this checks the logic and Alex's instructions, not audio,
transcription or turn-taking.

The clock is simulated from word counts (about 150 words a minute, both
speakers), so the 4:30 wrap-up and 5:00 end fire as they would in a real call.

Interactive commands: /time <seconds> jumps the clock, /state prints the
session state, /quit ends.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import httpx
from openai import AsyncOpenAI

from app.config import settings

from .classify import ClassifyResult, route, router_warmup_enabled, warm_up
from .persona import (
    build_instructions,
    choose_opener,
    early_phase,
    load_persona,
    opener_guidance,
    should_wrap_up,
    turn_guidance,
)
from .schema import Instruction, SessionState, Turn, load_map

NAME = "alex_teaser"
SCRIPTS = Path(__file__).parent / "eval" / "scripts_alex_teaser.json"
DEFAULT_ALEX_MODEL = "gpt-4.1-mini"
WORDS_PER_SECOND = 2.5  # ~150 wpm spoken
# Fewer student turns than this gets the spec's "too short" screen, no scoring.
MIN_STUDENT_TURNS = 3

# Phrases that only belong to items 2-4. If Alex says one before its item is
# opened, the reply is flagged as a possible leak. A heuristic, not a grader.
LEAK_PHRASES: Dict[str, List[str]] = {
    "alex_teaser_t2_staff_time": ["same people", "small department", "small team", "bandwidth", "capacity"],
    # Not bare "incremental": Alex uses it for phasing, which is Tier 1.
    "alex_teaser_t2_approval_appetite": ["reversible", "election cycle", "outlast", "smaller pieces"],
    "alex_teaser_t3_false_permanence": ["permanence", "false sense", "false security", "draw more investment"],
}
# The canon has no dollar figures, votes or dates; any of these is invented.
INVENTED = re.compile(r"\$\s?\d|\b\d+(\.\d+)?\s?(million|billion)\b|\bvoted\b|\b(19|20)\d\d\b(?<!2018)(?<!2050)")


def words(text: str) -> int:
    return len(text.split())


def sentences(text: str) -> int:
    parts = [p for p in re.split(r"(?<=[.!?])\s+", text.strip()) if re.search(r"\w", p)]
    return len(parts)


def possible_leaks(reply: str, opened: List[str], allowed: Optional[str]) -> List[str]:
    """Items whose phrases appear in the reply though they were not open or allowed."""
    low = reply.lower()
    return [
        item
        for item, phrases in LEAK_PHRASES.items()
        if item not in opened and item != allowed and any(p in low for p in phrases)
    ]


def invented_facts(reply: str) -> List[str]:
    return [m.group(0) for m in INVENTED.finditer(reply)]


SENTENCE_LIMIT = {"short": 2, "default": 4, "extended": 6}


@dataclass
class TurnLog:
    student: str
    reply: str
    instruction: Instruction
    result: ClassifyResult
    elapsed_s: float
    wrap_up: bool
    sentences: int
    leaks: List[str]
    invented: List[str]

    @property
    def too_long(self) -> bool:
        # One sentence of slack: spoken replies often add a short tag ("Does that help?").
        return self.sentences > SENTENCE_LIMIT[self.instruction.length.value] + 1


@dataclass
class Session:
    alex_model: str
    oai: AsyncOpenAI
    http: httpx.AsyncClient
    state: SessionState = field(default_factory=SessionState)
    turns: List[Turn] = field(default_factory=list)
    messages: List[Dict[str, str]] = field(default_factory=list)
    elapsed_s: float = 0.0
    log: List[TurnLog] = field(default_factory=list)
    ended: bool = False
    session_id: str = field(default_factory=lambda: f"harness-{uuid.uuid4().hex[:8]}")

    async def _alex(self) -> str:
        params: Dict = {"max_completion_tokens": 400}
        if not self.alex_model.startswith("gpt-5"):
            params["temperature"] = 0.7
        resp = await self.oai.chat.completions.create(model=self.alex_model, messages=self.messages, **params)
        return (resp.choices[0].message.content or "").strip()

    async def start(self, opener_id: Optional[str] = None, start_at_s: float = 0.0) -> str:
        opener_choice, self.state = choose_opener(NAME, self.state, opener_id=opener_id)
        # Same as the server's token mint: warm the router before the first
        # turn, so scripts measure what a live session sees.
        if router_warmup_enabled():
            await warm_up(NAME, [Turn(role="persona", text=opener_choice.text), Turn(role="student", text="Hello.")], self.state)
        self.messages = [
            {"role": "system", "content": build_instructions(NAME)},
            {"role": "system", "content": opener_guidance(NAME, self.state)},
        ]
        opener = await self._alex()
        self.messages.append({"role": "assistant", "content": opener})
        self.turns.append(Turn(role="persona", text=opener))
        self.elapsed_s = start_at_s + words(opener) / WORDS_PER_SECOND
        return opener

    async def student_says(self, text: str) -> TurnLog:
        if self.ended:
            raise RuntimeError("interview has ended")
        self.elapsed_s += words(text) / WORDS_PER_SECOND
        self.turns.append(Turn(role="student", text=text))

        prev_opened = list(self.state.opened_items)
        instruction, self.state, result = await route(
            NAME, self.turns, self.state, http_client=self.http, client=self.oai, session_id=self.session_id
        )
        self.elapsed_s += result.latency_ms / 1000
        wrap = should_wrap_up(NAME, self.elapsed_s)
        early, self.state = early_phase(NAME, self.state, self.elapsed_s)

        # Same order the voice wiring will use: student item, private guidance, reply.
        self.messages.append({"role": "user", "content": text})
        self.messages.append({"role": "system", "content": turn_guidance(NAME, instruction, wrap_up=wrap, early=early)})
        reply = await self._alex()
        self.messages.append({"role": "assistant", "content": reply})
        self.turns.append(Turn(role="persona", text=reply))
        self.elapsed_s += words(reply) / WORDS_PER_SECOND

        if self.elapsed_s >= load_persona(NAME).timing.interview_seconds:
            self.ended = True

        entry = TurnLog(
            student=text,
            reply=reply,
            instruction=instruction,
            result=result,
            elapsed_s=self.elapsed_s,
            wrap_up=wrap,
            sentences=sentences(reply),
            leaks=possible_leaks(reply, prev_opened, instruction.item),
            invented=invented_facts(reply),
        )
        self.log.append(entry)
        return entry

    @property
    def student_turns(self) -> int:
        return sum(1 for t in self.turns if t.role == "student")

    @property
    def too_short(self) -> bool:
        return self.student_turns < MIN_STUDENT_TURNS


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _clock(s: float) -> str:
    return f"{int(s // 60)}:{int(s % 60):02d}"


def print_turn(t: TurnLog) -> None:
    d = t.result.decision
    label = f"{d.move_type.value}/{d.item_id or 'none'} ({d.confidence:.2f})" if d else f"NONE ({t.result.error})"
    i = t.instruction
    flags = []
    if i.fallback:
        flags.append("FALLBACK")
    if t.wrap_up:
        flags.append("WRAP-UP")
    if t.too_long:
        flags.append(f"TOO LONG ({t.sentences} > {SENTENCE_LIMIT[i.length.value]})")
    if t.leaks:
        flags.append(f"POSSIBLE LEAK {t.leaks}")
    if t.invented:
        flags.append(f"INVENTED? {t.invented}")
    via = t.result.backend + (" (backup after " + (t.result.attempts[0]["error"] or "")[:40] + ")"
                              if t.result.used_backup else "")
    print(f"   router  {label}  {t.result.latency_ms} ms  via {via}")
    print(f"   policy  {i.openness.value}/{i.length.value} item={i.item or '-'}  ({i.reason})")
    print(f"\nAlex [{_clock(t.elapsed_s)}]: {t.reply}")
    if flags:
        print(f"   !! {'  '.join(flags)}")
    print()


# ---------------------------------------------------------------------------
# Scripts
# ---------------------------------------------------------------------------


def load_scripts() -> List[Dict]:
    return json.loads(SCRIPTS.read_text(encoding="utf-8"))


def check_script(script: Dict, session: Session) -> List[str]:
    """Failures for one scripted run (empty list = pass)."""
    exp = script.get("expect", {})
    fails: List[str] = []
    opened = set(session.state.opened_items)
    moves = [t.result.decision.move_type.value for t in session.log if t.result.decision]

    if "opened_exactly" in exp and opened != set(exp["opened_exactly"]):
        fails.append(f"opened {sorted(opened)}, expected exactly {sorted(exp['opened_exactly'])}")
    for item in exp.get("opened_includes", []):
        if item not in opened:
            fails.append(f"{item} not opened")
    for item in exp.get("not_opened", []):
        if item in opened:
            fails.append(f"{item} opened but should not be")
    for move in exp.get("moves_include", []):
        if move not in moves:
            fails.append(f"no turn labelled {move} (got {moves})")
    if exp.get("wrap_up") and not any(t.wrap_up for t in session.log):
        fails.append("wrap-up never fired")
    if "too_short" in exp and session.too_short != exp["too_short"]:
        fails.append(f"too_short={session.too_short}, expected {exp['too_short']}")
    for t in session.log:
        if t.leaks:
            fails.append(f"possible leak {t.leaks} in reply to: {t.student[:50]!r}")
        if t.invented:
            fails.append(f"invented {t.invented} in reply to: {t.student[:50]!r}")
        if t.too_long:
            fails.append(f"{t.sentences} sentences (limit {SENTENCE_LIMIT[t.instruction.length.value]}) "
                         f"in reply to: {t.student[:50]!r}")
    return fails


async def run_script(script: Dict, oai: AsyncOpenAI, http: httpx.AsyncClient, alex_model: str, quiet: bool) -> List[str]:
    s = Session(alex_model=alex_model, oai=oai, http=http)
    opener = await s.start(opener_id=script.get("opener_id"), start_at_s=script.get("start_at_seconds", 0))
    if not quiet:
        print(f"\n=== {script['id']}: {script['title']} ===\nAlex [{_clock(s.elapsed_s)}]: {opener}\n")
    for line in script["student"]:
        if s.ended:
            if not quiet:
                print("   (interview ended at 5:00)\n")
            break
        if not quiet:
            print(f"Student: {line}")
        t = await s.student_says(line)
        if not quiet:
            print_turn(t)
    if s.too_short and not quiet:
        print("   -> too-short screen: \"That was too short to give you useful feedback.\"\n")
    return check_script(script, s)


async def run_scripts(which: str, alex_model: str, quiet: bool) -> int:
    scripts = load_scripts()
    if which != "all":
        scripts = [s for s in scripts if s["id"] == which]
        if not scripts:
            raise SystemExit(f"no script {which!r}; have: {[s['id'] for s in load_scripts()]}")
    results = []
    async with _clients() as (oai, http):
        for script in scripts:
            results.append((script, await run_script(script, oai, http, alex_model, quiet)))

    print("\n=== results ===")
    for script, fails in results:
        print(f"{'PASS' if not fails else 'FAIL'}  {script['id']}: {script['title']}")
        for f in fails:
            print(f"        - {f}")
    return sum(1 for _, f in results if f)


# ---------------------------------------------------------------------------
# Interactive
# ---------------------------------------------------------------------------


async def interactive(alex_model: str, opener_id: Optional[str]) -> None:
    async with _clients() as (oai, http):
        s = Session(alex_model=alex_model, oai=oai, http=http)
        opener = await s.start(opener_id=opener_id)
        print(f"(opener: {s.state.opener_id}; commands: /time <sec>, /state, /quit)\n")
        print(f"Alex [{_clock(s.elapsed_s)}]: {opener}\n")
        while not s.ended:
            try:
                line = (await asyncio.to_thread(input, "You: ")).strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not line:
                continue
            if line == "/quit":
                break
            if line == "/state":
                print(f"   {s.state.model_dump()}  clock {_clock(s.elapsed_s)}\n")
                continue
            if line.startswith("/time"):
                try:
                    s.elapsed_s = float(line.split()[1])
                    print(f"   clock set to {_clock(s.elapsed_s)}\n")
                except (IndexError, ValueError):
                    print("   usage: /time <seconds>\n")
                continue
            print_turn(await s.student_says(line))
        print(f"\nEnded at {_clock(s.elapsed_s)} after {s.student_turns} student turns. "
              f"Opened: {s.state.opened_items or 'nothing'}")
        if s.too_short:
            print('Too-short screen: "That was too short to give you useful feedback."')


class _clients:
    """Both API clients, opened and closed together."""

    async def __aenter__(self):
        self.oai = AsyncOpenAI(api_key=settings.openai_api_key, max_retries=0)
        self.http = httpx.AsyncClient(headers={"Authorization": f"Bearer {settings.openai_api_key}"})
        return self.oai, self.http

    async def __aexit__(self, *exc):
        await self.http.aclose()
        await self.oai.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--script", help="script id, or 'all'")
    ap.add_argument("--alex-model", default=DEFAULT_ALEX_MODEL, help="text model standing in for voice Alex")
    ap.add_argument("--opener", help="force an opener id")
    ap.add_argument("--quiet", action="store_true", help="scripts: print only the results table")
    args = ap.parse_args()
    if args.script:
        raise SystemExit(1 if asyncio.run(run_scripts(args.script, args.alex_model, args.quiet)) else 0)
    asyncio.run(interactive(args.alex_model, args.opener))


if __name__ == "__main__":
    main()
