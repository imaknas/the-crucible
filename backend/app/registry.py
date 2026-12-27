"""Which models the app offers, and the defaults: policy, not facts.

What each provider model *is* (limits, capabilities, prices) is the catalog
(app/catalog). This module is read by every layer (services, llm, the CLI,
the MCP server, the HTTP routes), so it imports no web framework.
"""

from typing import Any, Dict, FrozenSet, List, Optional

from app.catalog.names import is_dated_snapshot, listed_id

# ─── Hardcoded Catalog ─────────────────────────────────────────

# Every ID here is verified against the provider's live model list and a real
# chat completion (last full check: 2026-09-26, all entries). Two entries previously shipped broken: `gpt-5.4-pro` and
# `gpt-5.5-pro` are not chat models (404 on v1/chat/completions), and
# `gemini-3-flash-lite-preview` no longer exists.
#
# `limit` is the soft context threshold that triggers summarisation/pruning in
# `graph.py:get_token_limit()` — deliberately conservative, not the hard API
# window. Anthropic values are 70% of the window reported by the models API.
#
# `long_output` is how many tokens (reasoning included) an answer at medium
# effort or above may take on a Gemini model that can write past 65,536
# ("long decode", https://aistudio.google.com/docs/long-decode). Google allows
# up to the whole window; this is twice the usual limit, which leaves room
# after a long think and bounds what one answer costs. Past the first stretch
# Google bills the prompt and the answer so far as input again for each
# stretch it goes on: a Carbon answer of 101,720 tokens to a prompt of 4,944
# was billed 193,141 input tokens, $2.81; a full one would be about $4.
GEMINI_LONG_OUTPUT = 131_072

MODEL_REGISTRY: Dict[str, Dict[str, Any]] = {
    # ─── OpenAI ────────────────────────────────────────────────
    "gpt-6.3-astra": {
        "family": "openai",
        "id": "gpt-6.3-astra",
        "name": "GPT-6.3 Astra",
        "desc": "Flagship",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-6.2-astra": {
        "family": "openai",
        "id": "gpt-6.2-astra",
        "name": "GPT-6.2 Astra",
        "desc": "Flagship",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-6.2-sol": {
        "family": "openai",
        "id": "gpt-6.2-sol",
        "name": "GPT-6.2 Sol",
        "desc": "Balanced",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-6-astra": {
        "family": "openai",
        "id": "gpt-6-astra",
        "name": "GPT-6 Astra",
        "desc": "Flagship",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-6.1-sol": {
        "family": "openai",
        "id": "gpt-6.1-sol",
        "name": "GPT-6.1 Sol",
        "desc": "Balanced",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-6.1-terra": {
        "family": "openai",
        "id": "gpt-6.1-terra",
        "name": "GPT-6.1 Terra",
        "desc": "Fast",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-6-sol": {
        "family": "openai",
        "id": "gpt-6-sol",
        "name": "GPT-6 Sol",
        "desc": "Balanced",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-6-luna": {
        "family": "openai",
        "id": "gpt-6-luna",
        "name": "GPT-6 Luna",
        "desc": "Fast",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5.6-terra": {
        "family": "openai",
        "id": "gpt-5.6-terra",
        "name": "GPT-5.6 Terra",
        "desc": "Flagship",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5.6-sol": {
        "family": "openai",
        "id": "gpt-5.6-sol",
        "name": "GPT-5.6 Sol",
        "desc": "Balanced",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5.6-luna": {
        "family": "openai",
        "id": "gpt-5.6-luna",
        "name": "GPT-5.6 Luna",
        "desc": "Fast",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5.5": {
        "family": "openai",
        "id": "gpt-5.5",
        "name": "GPT-5.5",
        "desc": "Flagship",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5.4": {
        "family": "openai",
        "id": "gpt-5.4",
        "name": "GPT-5.4",
        "desc": "Balanced",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5.4-mini": {
        "family": "openai",
        "id": "gpt-5.4-mini",
        "name": "GPT-5.4 Mini",
        "desc": "Balanced",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5.4-nano": {
        "family": "openai",
        "id": "gpt-5.4-nano",
        "name": "GPT-5.4 Nano",
        "desc": "Fast",
        "limit": 100_000,
        "native_search": True,
    },
    # Retained: existing threads/debates in the checkpoint DB reference these.
    "gpt-5.2": {
        "family": "openai",
        "id": "gpt-5.2",
        "name": "GPT-5.2",
        "desc": "Legacy",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5.2-pro": {
        "family": "openai",
        "id": "gpt-5.2-pro",
        "name": "GPT-5.2 Pro",
        "desc": "Reasoning",
        "limit": 100_000,
        "native_search": True,  # Answers only on the Responses API.
    },
    "gpt-5-mini": {
        "family": "openai",
        "id": "gpt-5-mini",
        "name": "GPT-5 Mini",
        "desc": "Legacy",
        "limit": 100_000,
        "native_search": True,
    },
    "gpt-5-nano": {
        "family": "openai",
        "id": "gpt-5-nano",
        "name": "GPT-5 Nano",
        "desc": "Legacy",
        "limit": 100_000,
        "native_search": True,
    },
    # ─── Anthropic ─────────────────────────────────────────────
    "claude-opus-5-6": {
        "family": "anthropic",
        "id": "claude-opus-5-6",
        "name": "Claude Opus 5.6",
        "desc": "Flagship",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-opus-5-5": {
        "family": "anthropic",
        "id": "claude-opus-5-5",
        "name": "Claude Opus 5.5",
        "desc": "Flagship",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-opus-5": {
        "family": "anthropic",
        "id": "claude-opus-5",
        "name": "Claude Opus 5",
        "desc": "Flagship",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-sonnet-5-6": {
        "family": "anthropic",
        "id": "claude-sonnet-5-6",
        "name": "Claude Sonnet 5.6",
        "desc": "Balanced",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-sonnet-5-5": {
        "family": "anthropic",
        "id": "claude-sonnet-5-5",
        "name": "Claude Sonnet 5.5",
        "desc": "Balanced",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-sonnet-5": {
        "family": "anthropic",
        "id": "claude-sonnet-5",
        "name": "Claude Sonnet 5",
        "desc": "Balanced",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-fable-5-2": {
        "family": "anthropic",
        "id": "claude-fable-5-2",
        "name": "Claude Fable 5.2",
        # Above Opus 5.6 by Anthropic's own models page (catalog/data/positioning.json).
        "desc": "Flagship",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-fable-5-1": {
        "family": "anthropic",
        "id": "claude-fable-5-1",
        "name": "Claude Fable 5.1",
        "desc": "Balanced",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-haiku-5-5": {
        "family": "anthropic",
        "id": "claude-haiku-5-5",
        "name": "Claude Haiku 5.5",
        "desc": "Fast",
        # Not the 1M window: a prompt over 100K tokens costs 5x per token,
        # so summarise before a thread gets there.
        "limit": 70_000,
        "native_search": True,
    },
    "claude-haiku-4-5-20251001": {
        "family": "anthropic",
        "id": "claude-haiku-4-5-20251001",
        "name": "Claude Haiku 4.5",
        "desc": "Fast",
        "limit": 140_000,  # 70% of 200k window
        "native_search": True,
    },
    # Retained: referenced by existing threads.
    "claude-opus-4-6": {
        "family": "anthropic",
        "id": "claude-opus-4-6",
        "name": "Claude Opus 4.6",
        "desc": "Legacy",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    "claude-sonnet-4-6": {
        "family": "anthropic",
        "id": "claude-sonnet-4-6",
        "name": "Claude Sonnet 4.6",
        "desc": "Legacy",
        "limit": 700_000,  # 70% of 1M window
        "native_search": True,
    },
    # ─── Google ────────────────────────────────────────────────
    "gemini-4-carbon": {
        "family": "google",
        "id": "gemini-4-carbon",
        "long_output": GEMINI_LONG_OUTPUT,
        "name": "Gemini 4 Carbon",
        "desc": "Flagship",
        "note": "Prefer medium effort, its provider's default. At high it may think for a quarter of an hour "
        "before its first word and cost two to four times as much: a review took 101,720 output tokens, "
        "17 minutes and $2.81 (2026-12-26).",
        "limit": 800_000,
        "native_search": True,
    },
    # Google answers this id with gemini-4-carbon from 2026-12-15; kept for
    # checkpoints that name it.
    "gemini-4-argon": {
        "family": "google",
        "id": "gemini-4-argon",
        "name": "Gemini 4 Argon",
        "desc": "Legacy",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-4-neon": {
        "family": "google",
        "id": "gemini-4-neon",
        "long_output": GEMINI_LONG_OUTPUT,
        "name": "Gemini 4 Neon",
        "desc": "Balanced",
        "limit": 800_000,
        "native_search": True,
    },
    # Listed also as gemini-4-helium, which Google answers with this id.
    "gemini-helium": {
        "family": "google",
        "id": "gemini-helium",
        "long_output": GEMINI_LONG_OUTPUT,
        "name": "Gemini Helium",
        "desc": "Fast",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-4-hydrogen": {
        "family": "google",
        "id": "gemini-4-hydrogen",
        "long_output": GEMINI_LONG_OUTPUT,
        "name": "Gemini 4 Hydrogen",
        "desc": "Fast",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-3.1-pro-preview": {
        "family": "google",
        "id": "gemini-3.1-pro-preview",
        "name": "Gemini 3.1 Pro",
        "desc": "Flagship",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-3.8-flash": {
        "family": "google",
        "id": "gemini-3.8-flash",
        "name": "Gemini 3.8 Flash",
        "desc": "Balanced",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-3.6-flash": {
        "family": "google",
        "id": "gemini-3.6-flash",
        "name": "Gemini 3.6 Flash",
        "desc": "Balanced",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-3.7-flash": {
        "family": "google",
        "id": "gemini-3.7-flash",
        "name": "Gemini 3.7 Flash",
        "desc": "Legacy",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-3.5-flash": {
        "family": "google",
        "id": "gemini-3.5-flash",
        "name": "Gemini 3.5 Flash",
        "desc": "Legacy",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-3.5-flash-lite": {
        "family": "google",
        "id": "gemini-3.5-flash-lite",
        "name": "Gemini 3.5 Flash-Lite",
        "desc": "Fast",
        "limit": 800_000,
        "native_search": True,
    },
    "gemini-3.1-flash-lite": {
        "family": "google",
        "id": "gemini-3.1-flash-lite",
        "name": "Gemini 3.1 Flash-Lite",
        "desc": "Fast",
        "limit": 800_000,
        "native_search": True,
    },
    # Research only: the older Gemini generation for the cross-generation runs
    # (roadmap 23). Google routes it to gemini-3.5-flash-lite from 2026-12-01.
    "gemini-2.5-flash": {
        "family": "google",
        "id": "gemini-2.5-flash",
        "name": "Gemini 2.5 Flash",
        "desc": "Legacy",
        "limit": 800_000,
        "native_search": True,
    },
    # Retained: referenced by existing threads/debates.
    "gemini-3-flash-preview": {
        "family": "google",
        "id": "gemini-3-flash-preview",
        "name": "Gemini 3 Flash",
        "desc": "Legacy",
        "limit": 800_000,
        "native_search": True,
    },
    # xAI bills the whole request at double the rate once a prompt reaches
    # 200k tokens (docs.x.ai pricing), so history is summarised before that.
    "grok-4.7": {
        "family": "xai",
        "id": "grok-4.7",
        "name": "Grok 4.7",
        "desc": "Flagship",
        "limit": 140_000,
        "native_search": True,
    },
    "grok-4.3": {
        "family": "xai",
        "id": "grok-4.3",
        "name": "Grok 4.3",
        "desc": "Balanced",
        "limit": 140_000,
        "native_search": True,
    },
    "grok-4.20-0309-non-reasoning": {
        "family": "xai",
        "id": "grok-4.20-0309-non-reasoning",
        "name": "Grok 4.20 (non-reasoning)",
        "desc": "Fast",
        "limit": 140_000,
        "native_search": True,
    },
}

# Single source of truth for defaults. These were previously duplicated across
# main.py, cli.py, graph.py and page.tsx, which is how they drifted stale.
# Each family's newest balanced model: gpt-6.2-sol costs what 6.1 Sol did,
# Sonnet 5.5, and Gemini 4 Neon ($3/$15, no dated price change; 4 Argon and
# Carbon double to $4/$20 on 2026-12-01; Argon is answered by Carbon from 2026-12-15).
DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_ARENA_MODELS = ["gpt-6.2-sol", "claude-sonnet-5-6", "gemini-4-neon"]
# Who writes a debate's argument map when the session names no one: the first
# of these with a key whose family wrote none of the answers (referee.default_synthesizer),
# and who writes an arena synthesis or a checklist when the caller names no one.
# Kept apart from DEFAULT_ARENA_MODELS on purpose: a referee is useful only
# from a family that isn't debating, so this list wants one more family than
# the default debate has: Grok writes the map for the default three-family debate.
REFEREE_MODELS = [*DEFAULT_ARENA_MODELS, "grok-4.7"]
# The reviewer to suggest from each family, for a caller choosing reviewers
# (MCP list_models, `crucible models`): the model its provider calls its most
# capable (catalog/data/positioning.json, tier "top"). Policy on top of that
# fact; tests/test_positioning.py keeps the two in step.
REVIEWER_MODELS = {
    "openai": "gpt-6.3-astra",
    "anthropic": "claude-fable-5-2",
    "google": "gemini-4-carbon",
    "xai": "grok-4.7",
}
# Models used to summarise history when the context limit is hit: the first
# offered one with an API key wins (a run may name another). Chosen with
# recall on, as the app runs (experiments/NOTES.md, pilot 22): gpt-6-luna was
# the only one no worse than the best on both scenarios (93/96 and 62/64
# facts) and the cheapest, ~1/25 of gemini-3.8-flash per summary at 2027
# prices. Its summaries alone keep much less (42/96): it relies on recall.
# gemini-3.8-flash keeps the most without recall; haiku trails on dense detail.
# On an Anthropic key alone it is claude-haiku-5-5: a tenth of claude-haiku-4-5's
# price and not detectably worse in the 2026-10-25 audit. (That audit's
# "4.5 harmful, 1.00 → 0.79" reading was a harness artifact; NOTES.md,
# 2026-10-25 "Harness bias".) Rescored, pilot 22's rule picks gemini-3.8-flash
# over luna by a margin inside the noise; luna stays first on cost (17–30×
# cheaper per summary) until a rerun on the fixed harness with more
# conversations settles it.
SUMMARIZER_MODELS = ["gpt-6-luna", "gemini-3.8-flash", "claude-haiku-5-5"]

# Which model chooses what to fetch back once history is summarized; the
# first offered one with an API key wins, none means no recall. Choosing is
# easy once the question is known: gpt-6-luna matched the strongest models
# at 1/24 the cost (30/32 off-goal facts; haiku 28, gemini-3.8-flash 31,
# gemini-3.5-flash-lite only 25), experiments/NOTES.md pilot 18.
RECALL_MODELS = ["gpt-6-luna", "claude-haiku-4-5-20251001", "gemini-3.8-flash"]

# Which model grades retrieved RAG chunks for relevance (one yes/no call per
# chunk, no tools); the first offered one with an API key wins, otherwise the
# answering model grades without tools. A short classification like recall's
# rewrite step, so the same small models, cheapest first.
GRADER_MODELS = RECALL_MODELS


FAMILY_META: Dict[str, Dict[str, str]] = {
    "openai": {"label": "OpenAI", "color": "#10b981", "env_key": "OPENAI_API_KEY"},
    "anthropic": {
        "label": "Anthropic",
        "color": "#f59e0b",
        "env_key": "ANTHROPIC_API_KEY",
    },
    "google": {"label": "Google", "color": "#ec4899", "env_key": "GOOGLE_API_KEY"},
    "xai": {"label": "xAI", "color": "#0ea5e9", "env_key": "XAI_API_KEY"},
}


def family_of(model: str | None) -> Optional[str]:
    """The family of a model id, of a provider's dated snapshot of one
    ("claude-opus-5-5-20260921"), or a family named as itself ("anthropic");
    None for anything else (a model this app doesn't know)."""
    if not model:
        return None
    if model in FAMILY_META:
        return model
    cfg = MODEL_REGISTRY.get(model)
    if cfg:
        return str(cfg["family"])
    base = listed_id(model, MODEL_REGISTRY)
    if base and is_dated_snapshot(model, base):
        return str(MODEL_REGISTRY[base]["family"])
    return None


def provider_label(model: str | None) -> str:
    """The name of a model's provider ("OpenAI"), for a person to read."""
    return FAMILY_META.get(family_of(model) or "", {}).get("label", "provider's")


def display_name(model_id: str | None) -> str:
    """
    Human-facing label for a model ID.

    Raw IDs like "claude-haiku-4-5-20251001" are 25 characters and get clipped
    mid-identifier wherever the UI shows them, so anything a person reads uses
    this instead. A dated snapshot of a registered model, as providers report
    the model that answered ("gpt-5.2-2025-12-11"), gets that model's name.
    Unknown IDs fall through unchanged.
    """
    if not model_id:
        return ""
    cfg = MODEL_REGISTRY.get(model_id)
    if cfg:
        return str(cfg["name"])
    base = listed_id(model_id, MODEL_REGISTRY)
    if base and is_dated_snapshot(model_id, base):
        return str(MODEL_REGISTRY[base]["name"])
    return "Synthesis" if model_id == "synthesis" else model_id


# A synthesis lane has no family; it gets its own colour.
SYNTHESIS_COLOR = "#8b5cf6"


def model_color(model_id: Optional[str], default: str = "#6366f1") -> str:
    """The colour of a model's family: what the UI and the CLI draw it in."""
    if model_id == "synthesis":
        return SYNTHESIS_COLOR
    family = family_of(model_id)
    return FAMILY_META[family]["color"] if family in FAMILY_META else default


def provider_env_keys() -> FrozenSet[str]:
    """The environment variable holding each family's API key."""
    return frozenset(meta["env_key"] for meta in FAMILY_META.values())


def models_by_family() -> Dict[str, List[Dict[str, Any]]]:
    """Registered models grouped under every family in FAMILY_META."""
    grouped: Dict[str, List[Dict[str, Any]]] = {family: [] for family in FAMILY_META}
    for cfg in MODEL_REGISTRY.values():
        if cfg.get("family") in grouped:
            grouped[cfg["family"]].append(cfg)
    return grouped
