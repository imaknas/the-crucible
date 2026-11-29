"""Long MCP tool calls run as jobs: start_job, job_status, job_result,
cancel_job, list_jobs (services/jobs.py)."""

import asyncio
import os
import sys
import time
from unittest.mock import patch

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from app.core import database as db
from app.llm import use_model_factory
from app.llm.fake import ScriptedModelFactory
from app.services.caller import CONFIGURED, reset_caller, set_caller
from app.services.runs import CALLER_KEY
from tests.storage_helpers import point

KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}
GPT, CLAUDE = "gpt-5.4", "claude-sonnet-5"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    point(monkeypatch, db_path=str(tmp_path / "jobs.sqlite"))
    # 0.1 s a word: a reply of ~25 words takes ~2.5 s, long enough to see jobs overlap.
    with use_model_factory(ScriptedModelFactory(delay=0.1)), patch.dict(os.environ, KEYS):
        yield


@pytest.fixture
def mcp_server():
    from app.mcp_server import mcp

    return mcp


async def _done(client, job_id):
    return (await client.call_tool("job_status", {"job_id": job_id, "wait_seconds": 30})).data


@pytest.mark.asyncio
async def test_jobs_run_side_by_side_and_answer_as_the_tool_does(mcp_server):
    async with Client(mcp_server) as client:
        t = time.monotonic()
        one = (await client.call_tool("invoke_arena", {"prompt": "Q1?", "models": [GPT], "synthesize": False})).data
        alone = time.monotonic() - t

        t = time.monotonic()
        jobs = [(await client.call_tool("start_job", {"tool": "invoke_arena", "arguments": {
            "prompt": f"Q{i}?", "models": [GPT], "synthesize": False}})).data for i in range(3)]
        assert all(j["status"] == "running" for j in jobs) and time.monotonic() - t < alone / 2
        statuses = [await _done(client, j["job_id"]) for j in jobs]
        together = time.monotonic() - t
        results = [(await client.call_tool("job_result", {"job_id": j["job_id"]})).data for j in jobs]
        listed = (await client.call_tool("list_jobs", {})).data["jobs"]

    assert all(s["status"] == "done" for s in statuses)
    # Three at once take about as long as one alone, not three times.
    assert together < 2 * alone
    assert set(results[0]["result"]) == set(one) and results[0]["result"]["answers"][0]["model"] == GPT
    assert {j["job_id"] for j in jobs} <= {j["job_id"] for j in listed}


@pytest.mark.asyncio
async def test_a_failed_job_says_why_and_an_unknown_tool_or_job_is_refused(mcp_server):
    async with Client(mcp_server) as client:
        job = (await client.call_tool("start_job", {"tool": "invoke_arena", "arguments": {"prompt": "Q?", "models": ["no-such-model"]}})).data
        status = await _done(client, job["job_id"])
        with pytest.raises(ToolError, match="Invalid model"):
            await client.call_tool("job_result", {"job_id": job["job_id"]})
        with pytest.raises(ToolError, match="A job runs one of"):
            await client.call_tool("start_job", {"tool": "delete_thread", "arguments": {}})
        with pytest.raises(ToolError, match="No job"):
            await client.call_tool("job_status", {"job_id": "job-missing"})
    assert status["status"] == "failed" and "Invalid model" in status["error"]


@pytest.mark.asyncio
async def test_a_job_still_running_has_no_result_yet_and_carries_its_caller(mcp_server):
    token = set_caller("notes-app", CONFIGURED)
    try:
        async with Client(mcp_server) as client:
            job = (await client.call_tool("start_job", {"tool": "invoke_arena", "arguments": {
                "prompt": "Q?", "models": [GPT], "synthesize": False}})).data
            with pytest.raises(ToolError, match="still running"):
                await client.call_tool("job_result", {"job_id": job["job_id"]})
            await _done(client, job["job_id"])
            result = (await client.call_tool("job_result", {"job_id": job["job_id"]})).data["result"]
    finally:
        reset_caller(token)
    from app.services import arena

    async with arena.open_graph() as g:
        state = await g.aget_state({"configurable": {"thread_id": result["thread_id"],
                                                     "checkpoint_id": result["answers"][0]["checkpoint_id"]}})
    assert state.metadata.get(CALLER_KEY) == "notes-app"


@pytest.mark.asyncio
async def test_a_cancelled_debate_job_is_left_interrupted(mcp_server):
    async with Client(mcp_server) as client:
        job = (await client.call_tool("start_job", {"tool": "run_debate", "arguments": {
            "prompt": "Tabs or spaces?", "models": [GPT, CLAUDE], "max_rounds": 2}})).data
        await asyncio.sleep(1)
        cancelled = (await client.call_tool("cancel_job", {"job_id": job["job_id"]})).data
    assert cancelled["status"] == "cancelled"
    [session] = db.list_debate_sessions()
    assert session["status"] == "interrupted"


@pytest.mark.asyncio
async def test_a_server_stopped_mid_debate_leaves_it_interrupted_not_running(tmp_path):
    """A real stdio server: a client stops its server with SIGTERM (then
    SIGKILL) a couple of seconds after closing stdin, before a debate's run
    could settle; the server settles what it holds on SIGTERM."""
    import signal
    import sqlite3
    import subprocess
    from uuid import uuid4

    from fastmcp.client.transports import StdioTransport

    marker = f"crucible-test-{uuid4().hex[:8]}"
    env = {**os.environ, **KEYS, "CRUCIBLE_FAKE_LLM": "1", "CRUCIBLE_FAKE_LLM_DELAY": "0.2",
           "DATABASE_PATH": str(tmp_path / "jobs.sqlite"), "UPLOAD_DIR": str(tmp_path / "u"),
           "CHROMA_DIR": str(tmp_path / "c")}
    run = f"import runpy; runpy.run_module('app.mcp_server', run_name='__main__')  # {marker}"
    transport = StdioTransport(command=sys.executable, args=["-c", run], env=env,
                               cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    def status():
        return sqlite3.connect(tmp_path / "jobs.sqlite").execute("SELECT status FROM debate_sessions").fetchall()

    pid = None
    try:
        async with Client(transport) as client:
            await client.call_tool("start_job", {"tool": "run_debate", "arguments": {
                "prompt": "[[slow]] Tabs or spaces?", "models": [GPT, CLAUDE], "max_rounds": 2}})
            await asyncio.sleep(2)
            assert status() == [("running",)]
            pid = int(subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.split()[0])
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                if status() != [("running",)]:
                    break
                await asyncio.sleep(0.1)
            assert status() == [("interrupted",)]
    finally:
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
