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
from app.services.caller import WEB_UI, caller_from_env, reset_caller, set_caller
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


def test_the_caller_is_what_the_environment_names_never_a_guess():
    assert caller_from_env({"BRUNNA_CALLER": "notes-app", "CLAUDE_PROJECT_DIR": "/work/other"}) == "notes-app"
    assert caller_from_env({"CLAUDE_PROJECT_DIR": "/work/notes-app"}) == "notes-app"
    # A worktree session runs for its project, not for the worktree.
    assert caller_from_env({"CLAUDE_PROJECT_DIR": "/work/notes-app/.claude/worktrees/fix-x"}) == "notes-app"
    assert caller_from_env({}) is None and caller_from_env({"BRUNNA_CALLER": " "}) is None


def test_a_stored_call_carries_the_caller_it_was_made_for():
    msg = AIMessage(content="x", usage_metadata=dict(USAGE))
    assert "caller" not in call_entry(msg, GPT, "summary")
    token = set_caller("notes-app")
    try:
        assert call_entry(msg, GPT, "summary")["caller"] == "notes-app"
    finally:
        reset_caller(token)


@pytest.mark.asyncio
async def test_spend_adds_up_each_projects_replies_and_reviews():
    from app.mcp_server import mcp

    token = set_caller("notes-app")
    try:
        async with Client(mcp) as client:
            res = (await client.call_tool("invoke_arena", {"prompt": "Q?", "models": [GPT, CLAUDE], "synthesize": False})).data
            await client.call_tool("review_answers", {"thread_id": res["thread_id"]})
    finally:
        reset_caller(token)
    token = set_caller(WEB_UI)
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
    kinds = {c["kind"] for c in calls if c["caller"] == "notes-app"}
    assert kinds == {"reply", "peer review"}
    assert {r["key"] for r in spend.spend(calls, by="model")} == {GPT, CLAUDE}
    assert spend.spend(calls, since="2999-01-01") == []
    with pytest.raises(ValueError):
        spend.spend(calls, by="colour")
