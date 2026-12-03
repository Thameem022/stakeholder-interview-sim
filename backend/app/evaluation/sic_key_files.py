"""Where a session's SIC key comes from.

Each persona has one key, sic_keys/<persona_id>_sic_key.json. A scenario can
grade against its own key instead (the SES teaser grades Alex against 4 items,
not her 15). Both SIC and IQR resolve keys here, so a session's coverage and
its moments always name the same items.

A scenario key never falls back to the persona's full key: grading a teaser
against the 15-item catalogue would produce a confident report about items the
interview never set up.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

SIC_KEYS_DIR = Path(__file__).parent / "sic_keys"

# scenario_id -> key file stem (sic_keys/<stem>_sic_key.json).
SCENARIO_KEYS = {
    "teaser_study_that_stalled": "alex_martinez_teaser",
}


def sic_key_path(persona_id: str, scenario_id: Optional[str] = None) -> Path:
    if scenario_id:
        stem = SCENARIO_KEYS.get(scenario_id)
        if stem is None:
            raise KeyError(f"no SIC key registered for scenario {scenario_id!r}")
    else:
        stem = persona_id
    return SIC_KEYS_DIR / f"{stem}_sic_key.json"


def load_scenario_key(persona_id: str, scenario_id: str) -> dict:
    """Load a scenario's key and check it belongs to this persona and scenario.

    Raises FileNotFoundError / ValueError; never returns another key.
    """
    path = sic_key_path(persona_id, scenario_id)
    if not path.is_file():
        raise FileNotFoundError(f"SIC key for scenario {scenario_id!r} is missing: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("persona_id") != persona_id or data.get("scenario_id") != scenario_id:
        raise ValueError(
            f"{path.name} is for {data.get('persona_id')}/{data.get('scenario_id')}, "
            f"not {persona_id}/{scenario_id}"
        )
    if not data.get("sic_catalog"):
        raise ValueError(f"{path.name} has no sic_catalog items")
    return data


# ── Scenario IQR config ─────────────────────────────────────────────────────
# A scenario can also change IQR's inputs (not its rubric): rapport anchors,
# an extra scenario-context block, and the number of moments. These live in
# scenario_configs/<scenario_id>.json.

SCENARIO_CONFIGS_DIR = Path(__file__).parent / "scenario_configs"


def load_scenario_config(scenario_id: str) -> dict:
    """IQR inputs for a scenario. Raises if missing or malformed; never returns another's."""
    path = SCENARIO_CONFIGS_DIR / f"{scenario_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"IQR config for scenario {scenario_id!r} is missing: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("scenario_id") != scenario_id:
        raise ValueError(f"{path.name} is for scenario {data.get('scenario_id')!r}, not {scenario_id!r}")
    context = data.get("iqr_scenario_context")
    if not context or not isinstance(context, list):
        raise ValueError(f"{path.name} needs iqr_scenario_context (a list of lines)")
    if not (data.get("iqr_rapport_anchors") or {}).get("summary"):
        raise ValueError(f"{path.name} needs iqr_rapport_anchors")
    if int(data.get("max_moments", 0)) < 1:
        raise ValueError(f"{path.name} needs max_moments >= 1")
    return data
