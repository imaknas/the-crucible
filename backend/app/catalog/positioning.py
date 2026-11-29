"""How each provider positions its own models (data/positioning.json).

A fact about the provider, kept by hand from its model overview page, like
prices: no API reports it. Which model the app recommends from it is policy
(registry.REVIEWER_MODELS).
"""

import json
from dataclasses import dataclass
from pathlib import Path

DEFAULT_POSITIONING = Path(__file__).parent / "data" / "positioning.json"

# Most capable first.
TIERS = ("top", "high", "mid", "fast")


@dataclass(frozen=True)
class Positioning:
    tier: str
    says: str
    source: str
    checked: str


def load_positioning(path: Path = DEFAULT_POSITIONING) -> dict[str, Positioning]:
    data = json.loads(path.read_text())
    sources = data["sources"]
    out = {}
    for model_id, d in data["models"].items():
        if d.get("source") not in sources:
            raise ValueError(f"positioning of {model_id} has no known source")
        if d.get("tier") not in TIERS:
            raise ValueError(f"positioning of {model_id} has an unknown tier {d.get('tier')!r}")
        out[model_id] = Positioning(tier=d["tier"], says=d["says"], source=sources[d["source"]], checked=data["checked"])
    return out
