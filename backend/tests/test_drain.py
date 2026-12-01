"""brunna's drain notice (services/drain.py): a real stdio server takes no
new jobs, finishes what it holds, and exits by itself with status 0, at
once when idle (brunna's check allows 30 s)."""

import pytest

from tests.stdio_server import StdioServer as _Server


@pytest.mark.asyncio
async def test_an_idle_server_exits_at_once_with_status_0(tmp_path):
    server = await _Server.start(tmp_path)
    try:
        await server.notify("notifications/brunna/drain", {"v": 1})
        assert await server.exited_within(30) == 0
    finally:
        server.kill()


@pytest.mark.asyncio
async def test_a_draining_server_finishes_its_job_takes_no_new_one_then_exits(tmp_path):
    server = await _Server.start(tmp_path, delay="0.05")
    try:
        started = await server.call("start_job", {"tool": "invoke_arena", "arguments": {
            "prompt": "Q?", "models": ["gpt-5.4"], "synthesize": False}})
        job_id = started["structuredContent"]["job_id"]
        await server.notify("notifications/brunna/drain", {"v": 1})
        refused = await server.call("start_job", {"tool": "invoke_arena", "arguments": {"prompt": "Q2?"}})
        assert refused["isError"] and "newer version" in refused["content"][0]["text"]
        # Still answering while it holds the job, then gone.
        assert await server.exited_within(60) == 0
    finally:
        server.kill()
    # The job finished before the server left, and its record says so.
    import sqlite3

    row = sqlite3.connect(tmp_path / "d.sqlite").execute("SELECT status FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    assert row == ("done",)
