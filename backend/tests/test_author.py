"""invoke_arena's `author`: the model that wrote what the answers review."""

import os
from unittest.mock import patch

import pytest
from fastmcp import Client
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.llm import CallableModelFactory, use_model_factory
from app.registry import DEFAULT_ARENA_MODELS, family_of
from app.services import arena
from tests.storage_helpers import point

KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}
GPT, CLAUDE, GEMINI = "gpt-5.4", "claude-sonnet-5", "gemini-4-neon"
OPUS = "claude-opus-5-5"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    point(monkeypatch, db_path=str(tmp_path / "author.sqlite"))
    factory = CallableModelFactory(lambda m, _t: FakeListChatModel(responses=[f"reply from {m}"]))
    with use_model_factory(factory), patch.dict(os.environ, KEYS):
        yield


@pytest.fixture
def mcp_server():
    from app.mcp_server import mcp

    return mcp


def test_a_provider_is_known_by_its_model_its_dated_id_or_its_name():
    assert family_of(OPUS) == family_of("claude-opus-5-5-20260921") == family_of("anthropic") == "anthropic"
    assert family_of("some-other-model") is None


def test_the_author_is_left_out_of_the_default_models_but_kept_when_named():
    author = DEFAULT_ARENA_MODELS[0]
    assert author not in arena.resolve_panel(None, author)
    assert arena.resolve_panel([author, GEMINI], author) == [author, GEMINI]


def test_warnings_name_the_author_and_its_provider():
    [itself, kin] = arena.panel_warnings([OPUS, CLAUDE, GPT], [OPUS, CLAUDE, GPT], author=OPUS)
    assert "reviews it too" in itself and "from the author's provider (Anthropic)" in kin
    [synth] = arena.panel_warnings([GPT, GEMINI], [GPT, GEMINI], synthesizer=CLAUDE, author=OPUS)
    assert "writes the synthesis and comes from the author's provider" in synth
    [unknown] = arena.panel_warnings([GPT, GEMINI], [GPT, GEMINI], author="my-own-model")
    assert "isn't a model this app knows" in unknown
    assert arena.panel_warnings([GPT, GEMINI], [GPT, GEMINI], author=OPUS) == []


@pytest.mark.asyncio
async def test_the_synthesis_and_a_later_one_keep_the_authors_provider_out(mcp_server):
    async with Client(mcp_server) as client:
        res = (await client.call_tool("invoke_arena", {
            "prompt": "Review this plan.", "models": [GPT, GEMINI], "author": OPUS,
        })).data
        # The outsider would be Claude, the author's provider: none is left
        # with a key, so the first reviewer writes it, and a warning says so.
        assert res["synthesis"]["model"] == GPT
        assert any("also answered" in w for w in res["warnings"])
        later = (await client.call_tool("synthesize_answers", {
            "thread_id": res["thread_id"], "checkpoint_ids": [a["checkpoint_id"] for a in res["answers"]],
        })).data
    # The author was recorded on the turn, so this synthesis knows it too.
    assert later["synthesis"]["model"] == GPT


@pytest.mark.asyncio
async def test_without_an_author_the_outsider_is_claude(mcp_server):
    async with Client(mcp_server) as client:
        res = (await client.call_tool("invoke_arena", {"prompt": "Review this plan.", "models": [GPT, GEMINI]})).data
    assert family_of(res["synthesis"]["model"]) == "anthropic"
