"""A model still answering when an arena turn's time runs out: kept
running into its turn (arena.LateAnswers) rather than cancelled and billed
anyway; a job gives the models longer."""

import asyncio
import os
import time
from unittest.mock import patch

import pytest
from fastmcp import Client
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.llm import CallableModelFactory, use_model_factory
from app.services import arena, history
from tests.storage_helpers import point

KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}
FAST, SLOW = "gpt-5.4", "claude-sonnet-5"
# FAST must finish its whole graph run within TIMEOUT, SLOW must not: the
# margins are wide because the suite also runs on a loaded machine, where a
# fake model's turn has taken several times its usual half second.
TIMEOUT, SLOW_S = 2.0, 4.0


class _Model(FakeListChatModel):
    pause: float = 0.0

    def _generate(self, *args, **kwargs):
        time.sleep(self.pause)
        return super()._generate(*args, **kwargs)

    def _stream(self, messages, *args, **kwargs):
        time.sleep(self.pause)
        if "[[fail]]" in str(messages[-1].content):
            raise RuntimeError("model failed")
        yield from super()._stream(messages, *args, **kwargs)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    point(monkeypatch, db_path=str(tmp_path / "late.sqlite"))
    factory = CallableModelFactory(lambda m, _t: _Model(responses=[f"reply from {m}"], pause=SLOW_S if m == SLOW else 0))
    with use_model_factory(factory), patch.dict(os.environ, KEYS):
        yield


async def _until(done, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not done() and time.monotonic() < deadline:
        await asyncio.sleep(0.1)


async def _replies(g, thread_id):
    tree = await history.compact_tree(g, thread_id)
    return {n["model"]: n for n in tree["nodes"] if n["role"] == "assistant"}


@pytest.mark.asyncio
async def test_a_timed_out_model_kept_running_lands_in_its_turn():
    late = arena.LateAnswers()
    async with arena.open_graph() as g:
        result = await arena.collect(arena.run_arena(g, "Q?", "t-late", [FAST, SLOW], {}, timeout=TIMEOUT, late=late))
        assert result["answers"][FAST]["error"] is None
        assert "still answering" in result["answers"][SLOW]["error"]
        assert late.running == 1
        await _until(lambda: not late.running)
        replies = await _replies(g, "t-late")
    assert set(replies) == {FAST, SLOW}
    assert replies[SLOW]["turn_id"] == replies[FAST]["turn_id"] and replies[SLOW]["metrics"] is not None


@pytest.mark.asyncio
async def test_without_a_place_to_finish_a_timed_out_model_is_stopped():
    async with arena.open_graph() as g:
        result = await arena.collect(arena.run_arena(g, "Q?", "t-cut", [FAST, SLOW], {}, timeout=TIMEOUT))
        await asyncio.sleep(SLOW_S - TIMEOUT + 1)
        replies = await _replies(g, "t-cut")
    assert result["answers"][SLOW]["error"].startswith("timed out") and "still answering" not in result["answers"][SLOW]["error"]
    assert set(replies) == {FAST}


@pytest.mark.asyncio
async def test_a_call_in_the_background_gives_the_models_longer_than_a_waiting_one(monkeypatch):
    from app.mcp_server import mcp
    from app.services.caller import set_caller

    monkeypatch.setattr(arena, "ARENA_TIMEOUT_SECONDS", TIMEOUT)
    monkeypatch.setattr(arena, "BACKGROUND_ARENA_TIMEOUT_SECONDS", SLOW_S * 5)
    args = {"prompt": "Q?", "models": [FAST, SLOW], "synthesize": False}
    async with Client(mcp) as client:
        waited = (await client.call_tool("invoke_arena", args)).data
        job = (await client.call_tool("start_job", {"tool": "invoke_arena", "arguments": args})).data
        await client.call_tool("job_status", {"job_id": job["job_id"], "wait_seconds": 60})
        result = (await client.call_tool("job_result", {"job_id": job["job_id"]})).data["result"]
    assert "timed out" in next(a for a in waited["answers"] if a["model"] == SLOW)["error"]
    assert all(a["error"] is None for a in result["answers"])

    # Called directly through the platform, which keeps a long call going in
    # the background: as long as a job, not cut at the waiting client's limit.
    set_caller("a-project", "platform")
    async with Client(mcp) as client:
        direct = (await client.call_tool("invoke_arena", args)).data
    assert all(a["error"] is None for a in direct["answers"])


def test_the_limits_fit_the_slowest_models():
    # Grok 4.7's slowest review took 1,694 s (2026-12-22).
    assert arena.BACKGROUND_ARENA_TIMEOUT_SECONDS > 1_694 * 1.5
    assert arena.LATE_LIMIT_SECONDS > arena.BACKGROUND_ARENA_TIMEOUT_SECONDS


def test_the_cli_waits_for_a_late_model_and_keeps_its_answer(monkeypatch):
    import json

    from typer.testing import CliRunner

    from app.cli import app as cli_app

    monkeypatch.setattr(arena, "ARENA_TIMEOUT_SECONDS", TIMEOUT)
    monkeypatch.setattr("app.cli._load_env", lambda: None)
    result = CliRunner().invoke(cli_app, ["arena", "Q?", "-m", FAST, "-m", SLOW, "-t", "t-cli-late",
                                          "--no-synthesize", "--format", "json"])
    assert result.exit_code == 0, (result.stdout, result.stderr)
    out = json.loads(result.stdout)
    # Past the time limit, but kept: the answer is there, not an error.
    assert out["answers"][SLOW]["error"] is None and out["answers"][SLOW]["content"] == f"reply from {SLOW}"
    assert out["answers"][SLOW]["checkpoint_id"]


@pytest.mark.asyncio
async def test_a_kept_call_still_answering_at_the_late_limit_is_stopped_and_writes_nothing():
    # A hung provider call would otherwise be held for good, and a draining
    # server waits for every kept call.
    late = arena.LateAnswers(limit_s=TIMEOUT + 1)
    async with arena.open_graph() as g:
        result = await arena.collect(arena.run_arena(g, "Q?", "t-cap", [FAST, SLOW], {}, timeout=TIMEOUT, late=late))
        assert "still answering" in result["answers"][SLOW]["error"]
        assert late.running == 1
        ended = await late.settle()
        assert late.running == 0
        assert [e["model"] for e in ended] == [SLOW] and ended[0]["error"].startswith("stopped")
        await asyncio.sleep(SLOW_S - TIMEOUT)  # the worker thread's reply, if any, would have landed by now
        replies = await _replies(g, "t-cap")
    assert set(replies) == {FAST}


@pytest.mark.asyncio
async def test_a_time_limit_already_past_the_late_limit_keeps_nothing():
    late = arena.LateAnswers(limit_s=TIMEOUT / 2)
    async with arena.open_graph() as g:
        result = await arena.collect(arena.run_arena(g, "Q?", "t-past", [FAST, SLOW], {}, timeout=TIMEOUT, late=late))
    assert late.running == 0
    assert result["answers"][SLOW]["error"].startswith("timed out") and "still answering" not in result["answers"][SLOW]["error"]


@pytest.mark.asyncio
async def test_a_new_thread_a_late_model_is_still_answering_into_is_kept_and_named(monkeypatch):
    # Every model past its time on a new thread: the thread used to be
    # removed as one whose first turn failed, so the reply (and its cost)
    # landed nowhere anyone could find.
    from fastmcp.exceptions import ToolError

    from app.mcp_server import LATE, mcp

    monkeypatch.setattr(arena, "ARENA_TIMEOUT_SECONDS", 0.5)
    async with Client(mcp) as client:
        with pytest.raises(ToolError) as refused:
            await client.call_tool("invoke_arena", {"prompt": "Q?", "models": [SLOW], "synthesize": False})
        thread_id = str(refused.value).split("(thread ")[1].split(")")[0]
        assert "still answering" in str(refused.value)
        await _until(lambda: not LATE.running)
        messages = (await client.call_tool("get_thread_messages", {"thread_id": thread_id})).data
    # The graph held for it is closed too: a draining server waits on LATE.running.
    assert LATE.running == 0
    assert any(m.get("model") == SLOW and m["content"] == f"reply from {SLOW}" for m in messages["messages"]), messages


@pytest.mark.asyncio
async def test_a_new_thread_whose_models_all_failed_is_still_removed():
    from fastmcp.exceptions import ToolError

    from app.mcp_server import mcp
    from app.services import threads

    async with Client(mcp) as client:
        with pytest.raises(ToolError) as refused:
            await client.call_tool("invoke_arena", {"prompt": "Q? [[fail]]", "models": [FAST], "synthesize": False})
    assert "(thread" not in str(refused.value)
    assert threads.list_threads() == []
