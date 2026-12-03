"""One structured record per routed turn.

Every turn the router handles produces a record saying what the router
labelled, how long it took, which calls were made (primary, backup), and what
the policy told the persona and why. When Alex stays general, the record shows
whether that was the student's question or a router timeout/error.

Records go to the `app.disclosure_router.turns` logger as one JSON line each
(a fallback turn also gets a short readable line on
`app.disclosure_router.fallbacks`), and, if DISCLOSURE_ROUTER_LOG_PATH is set, are appended to that JSONL file.
Writing a record never raises: logging must not break an interview. A
database table replaces the file when the router is wired into the app.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from .schema import Instruction, SessionState, load_map

if TYPE_CHECKING:  # avoid an import cycle with classify.py
    from .classify import ClassifyResult

logger = logging.getLogger("app.disclosure_router.turns")
# One readable WARNING line per fallback turn, kept apart from the JSON records.
fallback_logger = logging.getLogger("app.disclosure_router.fallbacks")

# Only the top choices of each probability list are kept, to keep lines short.
TOP_PROBABILITIES = 3


def _top(probs: Any) -> Any:
    if isinstance(probs, list):
        ranked = sorted(probs, key=lambda p: p.get("probability", 0), reverse=True)
        return [{"value": p.get("value"), "p": round(p.get("probability", 0), 3)} for p in ranked[:TOP_PROBABILITIES]]
    if isinstance(probs, (int, float)):
        return round(probs, 3)
    return probs


def fallback_reason(result: "ClassifyResult", instruction: Instruction) -> Optional[str]:
    """Why the persona got the safe default this turn, or None if it did not."""
    if not instruction.fallback:
        return None
    if result.decision is None:
        reason = result.error or "no decision"
        stage = (result.diagnostics or {}).get("stage")
        if stage and stage != "done":
            reason += f" while {stage}"  # e.g. "timeout while waiting_for_server"
        return reason
    return instruction.reason  # unclear turn or low confidence


def build_record(
    name: str,
    result: "ClassifyResult",
    instruction: Instruction,
    before: SessionState,
    after: SessionState,
    *,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    d = result.decision
    newly_opened: List[str] = [i for i in after.opened_items if i not in before.opened_items]
    return {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "session_id": session_id,
        "scenario_id": load_map(name).scenario_id,
        "turn": after.turn,
        "opener_id": after.opener_id,
        # router
        "backend": result.backend,
        "model": result.model,
        "latency_ms": result.latency_ms,
        "attempts": result.attempts,
        "used_backup": result.used_backup,
        "error": result.error,
        "move_type": d.move_type.value if d else None,
        "target_item": d.item_id if d else None,
        "picked_up_cue": d.picked_up_cue if d else None,
        "confidence": round(d.confidence, 3) if d else None,
        "probabilities": {k: _top(v) for k, v in (result.probabilities or {}).items()} or None,
        "cached_tokens": result.cached_tokens,
        # policy
        "openness": instruction.openness.value,
        "length": instruction.length.value,
        "item": instruction.item,
        "fallback": instruction.fallback,
        "fallback_reason": fallback_reason(result, instruction),
        "policy_reason": instruction.reason,
        "newly_opened": newly_opened,
        "opened_items": list(after.opened_items),
    }


def failure_line(record: Dict[str, Any]) -> Optional[str]:
    """A short readable line for a turn that fell back, or None.

    The JSON record has everything; this is the line to spot in a server log.
    """
    if not record.get("fallback"):
        return None
    tries = []
    for a in record.get("attempts") or []:
        d = a.get("diagnostics") or {}
        parts = [f"{a.get('model')} {a.get('latency_ms')} ms {a.get('error') or 'ok'}"]
        if d:
            parts.append(f"stage={d.get('stage')} new_conn={d.get('new_connection')}")
            for k in ("tcp_ms", "tls_ms", "server_ms", "openai_processing_ms", "request_id"):
                if d.get(k) is not None:
                    parts.append(f"{k}={d[k]}")
        tries.append(" ".join(parts))
    return (
        f"FALLBACK session={record.get('session_id')} turn={record.get('turn')} "
        f"reason={record.get('fallback_reason')} | " + " ; ".join(tries)
    )


def log_turn(record: Dict[str, Any]) -> None:
    try:
        line = json.dumps(record, ensure_ascii=False, default=str)
        logger.info(line)
        summary = failure_line(record)
        if summary:
            fallback_logger.warning(summary)
        path = os.environ.get("DISCLOSURE_ROUTER_LOG_PATH")
        if path:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception as e:  # never let logging break an interview
        logger.warning("disclosure router: could not write turn log: %s", e)
