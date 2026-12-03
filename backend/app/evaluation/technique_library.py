"""The technique library: which move a report recommends, and the words it uses.

The judge model picks a technique id (from this persona's allowed list) and
fills a few slot values. Everything the student reads (the technique's name,
the stem, the example and why it works) comes from the library file here, so
advice is consistent across students, can be reworded without re-scoring, and
can never be a move the persona is built to shut down.

Contract (technique_library_v1.0.0.json `rules`, and the Technique Feedback
Build Plan):
- Allowed list per session: persona_fit `strong` or `neutral`. `avoid` is
  never sent to the model, and is rejected if returned.
- Distinct techniques per report; prefer strong over neutral.
- At most one advanced technique when the student is struggling.
- `their_words` must be the persona's exact words (substring of their turns).
- Every slot the stem needs is filled; `persona` is filled by code.
- An invalid id gets one retry (iqr_scorer); after that the moment renders
  without a technique. A moment without advice is still useful.

Versioned: techniques/v<version>/library.json. A stored report records the
version it was rendered with.
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

LIBRARY_VERSION = "1.0.0"
LIBRARY_DIR = Path(__file__).parent / "techniques"

# App persona ids -> the library's persona keys.
PERSONA_KEYS = {
    "alex_martinez": "alex",
    "michael_mike_alvarez": "mike",
    "sarah_donnelly": "sarah",
    "thomas_tom_caldwell": "tom",
}

ALLOWED_FITS = ("strong", "neutral")
# "Struggling" for the advanced-technique cap. The library leaves the threshold
# to the stakeholder; the SES teaser spec sets it at an overall score below 5.0.
STRUGGLING_BELOW = 5.0
MAX_ADVANCED_WHEN_STRUGGLING = 1

_SLOT_RE = re.compile(r"\{(\w+)\}")


def stem_slots(stem: str) -> List[str]:
    return _SLOT_RE.findall(stem)


@lru_cache(maxsize=None)
def load_library(version: str = LIBRARY_VERSION) -> Dict[str, Any]:
    """Load and validate a library version. Raises on anything malformed.

    Called at startup so a missing or broken file fails loudly there, not at
    scoring time.
    """
    path = LIBRARY_DIR / f"v{version}" / "library.json"
    if not path.is_file():
        raise FileNotFoundError(f"technique library {version} not found at {path}")
    lib = json.loads(path.read_text(encoding="utf-8"))
    if lib.get("version") != version:
        raise ValueError(f"{path} says version {lib.get('version')!r}, expected {version!r}")
    known_slots = set(lib.get("slots") or {})
    levels = set(lib.get("levels") or [])
    dims = set(lib.get("iqr_dimensions") or {})
    ids: Set[str] = set()
    for t in lib.get("techniques") or []:
        tid = t.get("id")
        if not tid or tid in ids:
            raise ValueError(f"technique id missing or duplicated: {tid!r}")
        ids.add(tid)
        for field in ("label", "stem", "example", "why_it_works", "level", "iqr_dimension"):
            if not t.get(field):
                raise ValueError(f"technique {tid} is missing {field}")
        if t["level"] not in levels or t["iqr_dimension"] not in dims:
            raise ValueError(f"technique {tid} has unknown level or dimension")
        unknown = set(stem_slots(t["stem"])) - known_slots
        if unknown:
            raise ValueError(f"technique {tid} stem uses unknown slots {sorted(unknown)}")
        for fit in (t.get("persona_fit") or {}).values():
            if fit not in ("strong", "neutral", "avoid"):
                raise ValueError(f"technique {tid} has persona_fit {fit!r}")
    if not ids:
        raise ValueError(f"{path} has no techniques")
    return lib


def _by_id(version: str = LIBRARY_VERSION) -> Dict[str, Dict[str, Any]]:
    return {t["id"]: t for t in load_library(version)["techniques"]}


def persona_key(persona_id: str) -> Optional[str]:
    return PERSONA_KEYS.get(persona_id)


def persona_first_name(persona_id: str, version: str = LIBRARY_VERSION) -> str:
    key = persona_key(persona_id)
    name = ((load_library(version).get("personas") or {}).get(key) or {}).get("name") if key else None
    return (name or persona_id.replace("_", " ").title()).split()[0]


def allowed_techniques(persona_id: str, version: str = LIBRARY_VERSION) -> List[Dict[str, Any]]:
    """Techniques this persona may be recommended: fit strong or neutral.

    A persona with no fit ratings falls back to the full library, with a
    warning (the same pattern as missing rapport anchors).
    """
    techniques = load_library(version)["techniques"]
    key = persona_key(persona_id)
    rated = [t for t in techniques if key and key in (t.get("persona_fit") or {})]
    if not rated:
        logger.warning("technique library has no persona_fit for %r; offering the full library", persona_id)
        return list(techniques)
    return [t for t in rated if t["persona_fit"][key] in ALLOWED_FITS]


def build_technique_block(
    persona_id: str, preferred: Iterable[str] = (), version: str = LIBRARY_VERSION
) -> str:
    """The TECHNIQUES list for the judge's system message.

    Ids, labels, dimension, level and fit, the slots each stem needs, and the
    model-only guidance (when to use, when not to, persona caution), and the
    stem template so slot values read as part of the sentence they land in.
    Never the example or why-it-works.
    """
    key = persona_key(persona_id)
    preferred = set(preferred)
    first = persona_first_name(persona_id, version)
    lines = [
        "TECHNIQUES — the only ids you may put in `technique_id` (or use null):",
    ]
    for t in allowed_techniques(persona_id, version):
        fit = (t.get("persona_fit") or {}).get(key, "neutral")
        tags = [t["iqr_dimension"], t["level"], fit] + (["preferred for this scenario"] if t["id"] in preferred else [])
        slots = [s for s in stem_slots(t["stem"]) if s != "persona"]
        lines.append(f"  - {t['id']} — \"{t['label']}\" [{' · '.join(tags)}]")
        lines.append(f"      slots: {', '.join(slots) if slots else 'none'}")
        lines.append(f"      renders as: {t['stem']}")
        lines.append(f"      use when: {t['when_to_use']}")
        lines.append(f"      not when: {t['when_not_to_use']}")
        caution = ((t.get("persona_caution") or {}).get(key) or {}).get("text") if key else None
        if caution:
            lines.append(f"      caution for {first}: {caution}")
    lines.append(
        "Slot meanings: topic = the case-relevant subject of the moment; their_words = a short "
        f"quote copied exactly from {first}'s turn; claim = a specific claim {first} made, "
        "paraphrased closely; tension = the two things that pull against each other, as a "
        "question-ready paraphrase. persona is filled by the server. Each value is "
        "inserted into the 'renders as' sentence as written, so write it to read naturally "
        "there (a noun phrase for topic, no leading 'how' or 'why')."
    )
    return "\n".join(lines)


def _normalize(text: str) -> str:
    text = (text or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", text).strip().strip('"').strip().lower()


def render_technique(
    technique_id: str,
    slots: Dict[str, str],
    persona_id: str,
    version: str = LIBRARY_VERSION,
) -> Optional[Dict[str, str]]:
    """The student-facing words for a technique, or None if a slot is missing."""
    t = _by_id(version).get(technique_id)
    if t is None:
        return None
    values = {k: (v or "").strip() for k, v in (slots or {}).items()}
    values["persona"] = persona_first_name(persona_id, version)
    if values.get("their_words"):
        values["their_words"] = f"“{values['their_words'].strip(chr(34)).strip()}”"
    needed = stem_slots(t["stem"])
    if any(not values.get(s) for s in needed):
        return None
    stem = t["stem"]
    for s in needed:
        stem = stem.replace("{" + s + "}", values[s])
    # Persona-specific examples are used once approved; until then the
    # stakeholder-approved general example.
    key = persona_key(persona_id)
    example = t["example"]
    if t.get("persona_examples_status") == "approved" and key and (t.get("persona_examples") or {}).get(key):
        example = t["persona_examples"][key]
    return {"name": t["label"], "stem": stem, "example": example, "why_it_works": t["why_it_works"]}


def invalid_technique_ids(moments: Sequence[Any], persona_id: str, version: str = LIBRARY_VERSION) -> List[str]:
    """Ids the judge returned that are not on this persona's allowed list."""
    allowed = {t["id"] for t in allowed_techniques(persona_id, version)}
    return [m.technique_id for m in moments if m.technique_id and m.technique_id not in allowed]


def apply_techniques(
    moments: Sequence[Any],
    persona_id: str,
    persona_turns: Sequence[str],
    overall_score: Optional[float],
    version: str = LIBRARY_VERSION,
) -> List[str]:
    """Validate each moment's technique and render it from the library, in place.

    A technique that fails any rule is removed from its moment (the moment
    stays). Returns the problems found, for logging.
    """
    allowed = {t["id"]: t for t in allowed_techniques(persona_id, version)}
    persona_text = _normalize(" ".join(persona_turns))
    struggling = overall_score is not None and overall_score < STRUGGLING_BELOW
    used: Set[str] = set()
    advanced = 0
    problems: List[str] = []

    def drop(m: Any, why: str) -> None:
        problems.append(f"{m.technique_id}: {why}")
        m.technique_id = None
        m.technique_slots = {}

    for m in moments:
        # Whatever the judge wrote here is discarded: code writes these.
        m.technique_name, m.technique_stem = "", ""
        m.technique_example, m.technique_why_it_works = None, None
        tid = m.technique_id
        if not tid:
            m.technique_id, m.technique_slots = None, {}
            continue
        t = allowed.get(tid)
        if t is None:
            drop(m, "not on this persona's allowed list")
            continue
        if tid in used:
            drop(m, "already recommended in this report")
            continue
        if struggling and t["level"] == "advanced" and advanced >= MAX_ADVANCED_WHEN_STRUGGLING:
            drop(m, "second advanced technique for a struggling student")
            continue
        words = (m.technique_slots or {}).get("their_words")
        if "their_words" in stem_slots(t["stem"]) and (not words or _normalize(words) not in persona_text):
            drop(m, "their_words is not the persona's exact words")
            continue
        rendered = render_technique(tid, m.technique_slots or {}, persona_id, version)
        if rendered is None:
            drop(m, "a slot the stem needs is empty")
            continue
        used.add(tid)
        advanced += t["level"] == "advanced"
        m.technique_name = rendered["name"]
        m.technique_stem = rendered["stem"]
        m.technique_example = rendered["example"]
        m.technique_why_it_works = rendered["why_it_works"]
    return problems


def technique_label(technique_id: str, version: str = LIBRARY_VERSION) -> Optional[str]:
    t = _by_id(version).get(technique_id)
    return t["label"] if t else None
