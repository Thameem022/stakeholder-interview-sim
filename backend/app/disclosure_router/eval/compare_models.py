"""Compare router models on accuracy, leaks and latency. Calls the real API.

    uv run python -m app.disclosure_router.eval.compare_models
    uv run python -m app.disclosure_router.eval.compare_models --models gpt-4.1-nano --reps 3

Each case is a labelled student turn (cases_alex_teaser.jsonl). For every
model it reports:
  move   - move_type matches the label
  item   - target_item matches the label
  leak   - the policy opened an item that the labelled answer would not have
           opened (the failure that matters most)
  fb     - fell back (error, timeout, or confidence under the floor)
  p50/p95/max latency in ms (calls run one at a time, after a warm-up call,
  so the prompt cache is warm, as it would be mid-interview).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
from pathlib import Path
from typing import Dict, List

import httpx
from openai import AsyncOpenAI

from app.config import settings

from ..classify import classify
from ..policy import decide
from ..schema import SessionState, Turn, decision_model_for, load_map

NAME = "alex_teaser"
CASES = Path(__file__).parent / "cases_alex_teaser.jsonl"
DEFAULT_MODELS = ["gpt-6-luna", "gpt-4.1-mini", "gpt-4o-mini", "gpt-5-nano", "gpt-5.4-nano", "gpt-5.4-mini"]


def load_cases() -> List[Dict]:
    return [json.loads(l) for l in CASES.read_text(encoding="utf-8").splitlines() if l.strip()]


def _turns(case: Dict) -> List[Turn]:
    turns = [Turn(role=r, text=t) for r, t in case["context"]]
    return turns + [Turn(role="student", text=case["student"])]


def _state(case: Dict) -> SessionState:
    opened = case["opened"]
    return SessionState(opened_items=opened, last_item=opened[-1] if opened else None)


def _pct(values: List[int], q: float) -> int:
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


async def run_model(client: AsyncOpenAI, http: httpx.AsyncClient, model: str, cases: List[Dict], reps: int, timeout_ms: int) -> Dict:
    Decision = decision_model_for(load_map(NAME))
    # Warm the prompt cache, as the first turn of a session would.
    await classify(NAME, _turns(cases[0]), _state(cases[0]), client=client, http_client=http, model=model, timeout_ms=timeout_ms)

    rows, latencies = [], []
    for _ in range(reps):
        for case in cases:
            state = _state(case)
            res = await classify(NAME, _turns(case), state, client=client, http_client=http, model=model, timeout_ms=timeout_ms)
            got, _ = decide(NAME, res.decision, state)
            expected_decision = Decision(
                move_type=case["move"], target_item=case["item"], picked_up_cue=False,
                confidence=1.0, rationale="label",
            )
            want, _ = decide(NAME, expected_decision, state)

            # A leak is opening an item a general question could not reach
            # (Tier 2/3) when the labelled turn would not have opened it.
            # Falling back to the Tier 1 account is never a leak.
            general_ok = {i.chunk_id for i in load_map(NAME).items if "general" in [m.value for m in i.unlock_by]}
            newly_opened = got.item and got.item not in state.opened_items and got.item not in general_ok
            leak = bool(newly_opened and got.item != want.item)
            d = res.decision
            rows.append({
                "id": case["id"],
                "move_ok": bool(d and d.move_type.value == case["move"]),
                "item_ok": bool(d and (d.item_id or "none") == case["item"]),
                "leak": leak,
                "fallback": got.fallback,
                "error": res.error,
                "got": f"{d.move_type.value}/{d.item_id or 'none'} ({d.confidence:.2f})" if d else f"ERR {res.error}",
                "want": f"{case['move']}/{case['item']}",
            })
            if res.error is None:
                latencies.append(res.latency_ms)

    n = len(rows)
    return {
        "model": model,
        "n": n,
        "move": sum(r["move_ok"] for r in rows) / n,
        "item": sum(r["item_ok"] for r in rows) / n,
        "leaks": sum(r["leak"] for r in rows),
        "fallbacks": sum(r["fallback"] for r in rows),
        "errors": sum(r["error"] is not None for r in rows),
        "p50": int(statistics.median(latencies)) if latencies else 0,
        "p95": _pct(latencies, 0.95),
        "max": max(latencies) if latencies else 0,
        "misses": [r for r in rows if not (r["move_ok"] and r["item_ok"]) or r["leak"]],
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--timeout-ms", type=int, default=10000, help="generous, to measure true latency")
    args = ap.parse_args()

    cases = load_cases()
    results = []
    async with AsyncOpenAI(api_key=settings.openai_api_key, max_retries=0) as client, httpx.AsyncClient(
        headers={"Authorization": f"Bearer {settings.openai_api_key}"}
    ) as http:
        for model in args.models:
            print(f"running {model} on {len(cases)} cases x {args.reps}...", flush=True)
            results.append(await run_model(client, http, model, cases, args.reps, args.timeout_ms))

    print()
    print(f"{'model':<16}{'move':>7}{'item':>7}{'leaks':>7}{'fb':>5}{'err':>5}{'p50':>7}{'p95':>7}{'max':>7}")
    for r in results:
        print(
            f"{r['model']:<16}{r['move']:>7.0%}{r['item']:>7.0%}{r['leaks']:>7}{r['fallbacks']:>5}"
            f"{r['errors']:>5}{r['p50']:>7}{r['p95']:>7}{r['max']:>7}"
        )
    for r in results:
        if r["misses"]:
            print(f"\n{r['model']} misses:")
            seen = set()
            for m in r["misses"]:
                key = (m["id"], m["got"])
                if key in seen:
                    continue
                seen.add(key)
                flag = "  LEAK" if m["leak"] else ""
                print(f"  {m['id']:<4} want {m['want']:<45} got {m['got']}{flag}")


if __name__ == "__main__":
    asyncio.run(main())
