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
        one = (await client.call_tool("invoke_arena", {"prompt": "Q1?", "models": [GPT], "synthesize": False})).data

        t = time.monotonic()
        jobs = [(await client.call_tool("start_job", {"tool": "invoke_arena", "arguments": {
            "prompt": f"Q{i}?", "models": [GPT], "synthesize": False}})).data for i in range(3)]
        assert all(j["status"] == "running" for j in jobs)
        statuses = [await _done(client, j["job_id"]) for j in jobs]
        together = time.monotonic() - t
        results = [(await client.call_tool("job_result", {"job_id": j["job_id"]})).data for j in jobs]
        listed = (await client.call_tool("list_jobs", {})).data["jobs"]

    assert all(s["status"] == "done" for s in statuses)
    # They overlapped: run one after another, the wall time would be the
    # sum of the three jobs' own times.
    assert together < 0.8 * sum(s["elapsed_s"] for s in statuses)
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
            for _ in range(150):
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


# ─── Another server on the same data ─────────────────────────────


def _jobs(**kw):
    from app.services.jobs import Jobs

    async def wait(seconds: float, answer: str = "done"):
        await asyncio.sleep(seconds)
        return {"answer": answer}

    return Jobs({"wait": wait}, **kw)


@pytest.mark.asyncio
async def test_another_server_answers_for_a_job_it_did_not_run():
    here, there = _jobs(), _jobs()
    job = await here.start("wait", {"seconds": 0.5})
    assert (await there.status(job["job_id"]))["status"] == "running"
    # It waits for the other server's job too, reading the record.
    assert (await there.status(job["job_id"], wait_s=5))["status"] == "done"
    assert (await there.get(job["job_id"]))["result"] == {"answer": "done"}
    await here.close()


@pytest.mark.asyncio
async def test_a_job_whose_server_stopped_beating_is_lost():
    from app.core.database import JobRows
    from app.services.jobs import LOST_AFTER_S

    later = time.time() + LOST_AFTER_S + 1
    here = _jobs()
    job = await here.start("wait", {"seconds": 30})
    there = _jobs(clock=lambda: later)
    seen = await there.status(job["job_id"])
    assert seen["status"] == "lost" and "ended before it finished" in seen["error"]
    await here.close()
    assert JobRows().get(job["job_id"])["status"] == "cancelled"


@pytest.mark.asyncio
async def test_a_job_running_here_is_never_lost_here():
    # The server running a job answers from its own copy of the record, whose
    # heartbeat it never re-reads: past LOST_AFTER_S that copy used to read as
    # "lost" while the job was still running (an arena turn past ~2 minutes).
    from app.services.jobs import LOST_AFTER_S

    now = [time.time()]
    here = _jobs(clock=lambda: now[0])
    job = await here.start("wait", {"seconds": 30})
    now[0] += LOST_AFTER_S + 30
    assert (await here.status(job["job_id"]))["status"] == "running"
    assert [j["status"] for j in await here.list() if j["job_id"] == job["job_id"]] == ["running"]
    await here.close()


@pytest.mark.asyncio
async def test_a_cancel_asked_of_another_server_reaches_it():
    here, there = _jobs(beat_s=0.2), _jobs()
    job = await here.start("wait", {"seconds": 30})
    await there.cancel(job["job_id"])
    for _ in range(50):
        if (await there.status(job["job_id"]))["status"] != "running":
            break
        await asyncio.sleep(0.1)
    assert (await there.status(job["job_id"]))["status"] == "cancelled"
    await here.close()


@pytest.mark.asyncio
async def test_a_project_lists_its_own_jobs_only():
    from app.services.caller import PLATFORM

    jobs = _jobs()
    token = set_caller("notes-app", PLATFORM)
    try:
        mine = await jobs.start("wait", {"seconds": 0})
    finally:
        reset_caller(token)
    token = set_caller("other-app", PLATFORM)
    try:
        theirs = await jobs.start("wait", {"seconds": 0})
        listed = {j["job_id"] for j in await jobs.list()}
    finally:
        reset_caller(token)
    assert theirs["job_id"] in listed and mine["job_id"] not in listed
    await jobs.close()


@pytest.mark.asyncio
async def test_a_job_runs_the_call_a_direct_call_would_and_refuses_a_bad_one():
    from app.services.jobs import Jobs

    seen = []

    async def count(rounds: int, label: str = "x"):
        seen.append((rounds, label))
        return {"rounds": rounds}

    jobs = Jobs({"count": count})
    job = await jobs.start("count", {"rounds": "2"})
    assert (await jobs.status(job["job_id"], wait_s=5))["status"] == "done"
    assert seen == [(2, "x")]
    for bad, why in (({"rounds": "two"}, "valid integer"), ({"rounds": 1, "bogus": 3}, "Unexpected keyword"),
                     ({}, "Missing required argument")):
        with pytest.raises(ValueError, match=why):
            await jobs.start("count", bad)
    # Refused before anything was recorded: only the good job exists.
    assert [j["job_id"] for j in await jobs.list()] == [job["job_id"]]
    await jobs.close()
