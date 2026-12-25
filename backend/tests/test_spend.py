"""Who made each model call (services/caller.py) and what the calls cost
by project, model or day (services/spend.py, `crucible spend`)."""

import os
from unittest.mock import patch

import pytest
from fastmcp import Client
from langchain_core.messages import AIMessage

from app.llm import use_model_factory
from app.llm.fake import ScriptedModelFactory
from app.services import arena, spend
from app.services.caller import CONFIGURED, PLATFORM, WEB, WEB_UI, caller_from_env, required, reset_caller, set_caller
from app.services.metrics import call_entry
from tests.storage_helpers import point

KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}
GPT, CLAUDE = "gpt-5.4", "claude-sonnet-5"
USAGE = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    point(monkeypatch, db_path=str(tmp_path / "spend.sqlite"))
    # The scripted models answer reviews in their form and report usage.
    with use_model_factory(ScriptedModelFactory(delay=0)), patch.dict(os.environ, KEYS):
        yield


def test_the_caller_is_what_the_platform_or_the_settings_name_never_a_guess():
    assert caller_from_env({"BRUNNA_CALLER": "notes-app", "CRUCIBLE_CALLER": "other"}) == ("notes-app", PLATFORM)
    assert caller_from_env({"CRUCIBLE_CALLER": "notes-app"}) == ("notes-app", CONFIGURED)
    # A tool-specific project folder is not a caller: it's a path any
    # process can set, and absent wherever brunna starts the server.
    assert caller_from_env({"CLAUDE_PROJECT_DIR": "/work/notes-app"}) == (None, None)
    assert caller_from_env({"BRUNNA_CALLER": " "}) == (None, None)


def test_model_calls_without_a_caller_are_refused_only_where_one_is_required():
    from app.services.caller import CallerRequired, CallerUnknown

    class Inner:
        def chat(self, model_id, toggles=None, **kw):
            return ("model", model_id, kw)

    factory = CallerRequired(Inner())
    with pytest.raises(CallerUnknown, match="CRUCIBLE_CALLER"):
        factory.chat(GPT)
    token = set_caller("notes-app", CONFIGURED)
    try:
        assert factory.chat(GPT, {}, effort="high") == ("model", GPT, {"effort": "high"})
    finally:
        reset_caller(token)
    assert not required({}) and required({"CRUCIBLE_REQUIRE_CALLER": "1"})


def test_a_stored_call_carries_the_caller_it_was_made_for():
    msg = AIMessage(content="x", usage_metadata=dict(USAGE))
    assert "caller" not in call_entry(msg, GPT, "summary")
    token = set_caller("notes-app", PLATFORM)
    try:
        entry = call_entry(msg, GPT, "summary")
        assert (entry["caller"], entry["caller_source"]) == ("notes-app", PLATFORM)
    finally:
        reset_caller(token)


@pytest.mark.asyncio
async def test_spend_adds_up_each_projects_replies_and_reviews():
    from app.mcp_server import mcp

    token = set_caller("notes-app", CONFIGURED)
    try:
        async with Client(mcp) as client:
            res = (await client.call_tool("invoke_arena", {"prompt": "Q?", "models": [GPT, CLAUDE], "synthesize": False})).data
            await client.call_tool("review_answers", {"thread_id": res["thread_id"]})
    finally:
        reset_caller(token)
    token = set_caller(WEB_UI, WEB)
    try:
        async with arena.open_graph() as g:
            await arena.collect(arena.run_arena(g, "Q?", "t-web", [GPT], {}))
    finally:
        reset_caller(token)
    async with arena.open_graph() as g:
        calls = await spend.recorded_calls(g)
    rows = {r["key"]: r for r in spend.spend(calls)}
    # Two answers and two reviewers' calls for the project, one answer for the web UI.
    assert rows["notes-app"]["calls"] == 4 and rows[WEB_UI]["calls"] == 1
    assert rows["notes-app"]["sources"] == [CONFIGURED] and rows[WEB_UI]["sources"] == [WEB]
    kinds = {c["kind"] for c in calls if c["caller"] == "notes-app"}
    assert kinds == {"reply", "peer review"}
    assert {r["key"] for r in spend.spend(calls, by="model")} == {GPT, CLAUDE}
    assert spend.spend(calls, since="2999-01-01") == []
    with pytest.raises(ValueError):
        spend.spend(calls, by="colour")


@pytest.mark.asyncio
async def test_a_process_that_requires_a_caller_answers_no_turn_without_one():
    from app.llm import factory as factory_mod
    from app.services.caller import enter_caller

    previous = factory_mod.default_model_factory()
    token = set_caller(None)
    try:
        enter_caller({"CRUCIBLE_REQUIRE_CALLER": "1"})
        async with arena.open_graph() as g:
            result = await arena.collect(arena.run_arena(g, "Q?", "t-refused", [GPT], {}))
        assert "CRUCIBLE_CALLER" in result["answers"][GPT]["error"]
    finally:
        factory_mod.install_model_factory(previous)
        reset_caller(token)


def test_a_renamed_projects_calls_are_summed_under_its_name_now():
    from app.services.caller import renames_from_env

    def call(caller, source, cost):
        return {"caller": caller, "source": source, "model": GPT, "day": "2026-12-01", "cost_usd": cost,
                "unpriced": 0, "input_tokens": 10, "output_tokens": 1}

    calls = [call("old-app", CONFIGURED, 1.0), call("new-app", PLATFORM, 2.0), call("other", PLATFORM, 0.5), call(None, None, 0.1)]
    renames = renames_from_env({"CRUCIBLE_CALLER_RENAMES": " old-app = new-app, "})
    rows = {r["key"]: r for r in spend.spend(calls, renames=renames)}
    assert set(rows) == {"new-app", "other", None}
    assert rows["new-app"]["calls"] == 2 and rows["new-app"]["cost_usd"] == 3.0
    assert rows["new-app"]["sources"] == [CONFIGURED, PLATFORM]
    assert calls[0]["caller"] == "old-app"
    assert renames_from_env({}) == {}
    for bad in ("old-app", "=new-app", "old-app="):
        with pytest.raises(ValueError, match="CRUCIBLE_CALLER_RENAMES"):
            renames_from_env({"CRUCIBLE_CALLER_RENAMES": bad})
