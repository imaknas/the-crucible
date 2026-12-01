"""The MCP tasks extension (app/mcp_tasks.py) on a real stdio server: a
client that opts in gets a task for a long tool call and collects the tool's
own result with tasks/get; every other call runs as it always did."""

import asyncio
import json
import sqlite3

import pytest

from tests.stdio_server import TASKS, StdioServer, envelope

ARENA = {"prompt": "Q?", "models": ["gpt-5.4"], "synthesize": False}


async def _get(server, task_id, tasks=True):
    return await server.request("tasks/get", {"taskId": task_id, "_meta": envelope(tasks)})


async def _settled(server, task_id, seconds=30):
    for _ in range(int(seconds * 10)):
        task = (await _get(server, task_id))["result"]
        if task["status"] != "working":
            return task
        await asyncio.sleep(0.1)
    raise AssertionError(f"task {task_id} still working after {seconds} s")


@pytest.mark.asyncio
async def test_an_opted_in_call_is_a_task_whose_result_is_the_tools_own(tmp_path):
    server = await StdioServer.start(tmp_path, handshake=False)
    try:
        # A client (brunna's proxy, say) learns the server offers tasks before calling.
        discovered = (await server.request("server/discover", {"_meta": envelope()}))["result"]
        assert TASKS in discovered["capabilities"]["extensions"]
        created = await server.call("invoke_arena", ARENA, envelope(tasks=True))
        assert created["resultType"] == "task" and created["status"] == "working"
        assert created["pollIntervalMs"] > 0 and created["ttlMs"] > 0
        task = await _settled(server, created["taskId"])

        # Not opted in: the call answers in place, as it always did.
        direct = await server.call("invoke_arena", ARENA, envelope())
        assert "taskId" not in direct
        assert task["status"] == "completed"
        assert task["result"]["structuredContent"].keys() == direct["structuredContent"].keys()
        assert task["result"]["structuredContent"]["answers"][0]["model"] == "gpt-5.4"
        assert json.loads(task["result"]["content"][0]["text"]) == task["result"]["structuredContent"]
        # The task is a job: job_status knows it by the same id.
        job = (await server.call("job_status", {"job_id": created["taskId"]}, envelope()))["structuredContent"]
        assert job["status"] == "done"

        # A short tool is never a task, opted in or not.
        listed = await server.call("list_jobs", {}, envelope(tasks=True))
        assert "taskId" not in listed and listed["structuredContent"]["jobs"]
    finally:
        server.kill()


@pytest.mark.asyncio
async def test_a_failed_task_answers_what_the_call_answers_and_bad_requests_are_refused(tmp_path):
    server = await StdioServer.start(tmp_path, handshake=False)
    try:
        bad = {"prompt": "Q?", "models": ["no-such-model"]}
        created = await server.call("invoke_arena", bad, envelope(tasks=True))
        task = await _settled(server, created["taskId"])
        direct = await server.call("invoke_arena", bad, envelope())
        assert task["status"] == "completed" and task["result"]["isError"] and direct["isError"]
        assert "Invalid model" in task["result"]["content"][0]["text"]
        assert "Invalid model" in direct["content"][0]["text"]

        # Arguments that don't fit are refused at once, as the direct call refuses them.
        unfit = await server.call("invoke_arena", {"prompt": "Q?", "bogus": 1}, envelope(tasks=True))
        assert "taskId" not in unfit and unfit["isError"] and "Unexpected keyword" in unfit["content"][0]["text"]

        not_declared = await _get(server, created["taskId"], tasks=False)
        assert not_declared["error"]["code"] == -32021
        assert (await _get(server, "job-missing"))["error"]["code"] == -32602
        update = await server.request("tasks/update", {"taskId": created["taskId"], "inputResponses": {},
                                                       "_meta": envelope(tasks=True)})
        assert "asks for no input" in update["error"]["message"]
    finally:
        server.kill()


@pytest.mark.asyncio
async def test_a_client_of_the_older_protocol_gets_no_task(tmp_path):
    # The extension exists only on the per-request protocol: an opt-in sent
    # over an initialize handshake is not one.
    server = await StdioServer.start(tmp_path)
    try:
        opt_in = {"io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS: {}}}}
        answered = await server.call("invoke_arena", ARENA, opt_in)
        assert "taskId" not in answered and answered["structuredContent"]["answers"]
    finally:
        server.kill()


@pytest.mark.asyncio
async def test_a_cancelled_debate_task_is_left_interrupted(tmp_path):
    server = await StdioServer.start(tmp_path, delay="0.2", handshake=False)
    try:
        created = await server.call("run_debate", {"prompt": "[[slow]] Tabs or spaces?",
                                                   "models": ["gpt-5.4", "claude-sonnet-5"], "max_rounds": 2},
                                    envelope(tasks=True))
        await asyncio.sleep(1)
        cancelled = await server.request("tasks/cancel", {"taskId": created["taskId"], "_meta": envelope(tasks=True)})
        assert cancelled["result"]["resultType"] == "complete"
        assert (await _get(server, created["taskId"]))["result"]["status"] == "cancelled"
    finally:
        server.kill()
    [(status,)] = sqlite3.connect(tmp_path / "d.sqlite").execute("SELECT status FROM debate_sessions").fetchall()
    assert status == "interrupted"


@pytest.mark.asyncio
async def test_another_server_on_the_same_data_answers_for_a_task(tmp_path):
    # The server brunna switches to after draining this one, say.
    here = await StdioServer.start(tmp_path, delay="0.05", handshake=False)
    there = await StdioServer.start(tmp_path, handshake=False)
    try:
        # Both up before the task starts, and a reply slow enough to be read mid-way.
        for server in (here, there):
            await server.request("server/discover", {"_meta": envelope()})
        created = await here.call("invoke_arena", {**ARENA, "prompt": "[[slow]] Q?"}, envelope(tasks=True))
        assert (await _get(there, created["taskId"]))["result"]["status"] == "working"
        task = await _settled(there, created["taskId"])
        assert task["status"] == "completed" and task["result"]["structuredContent"]["answers"]
    finally:
        here.kill()
        there.kill()


@pytest.mark.asyncio
async def test_a_draining_server_takes_no_new_task(tmp_path):
    server = await StdioServer.start(tmp_path, delay="0.05", handshake=False)
    try:
        held = await server.call("invoke_arena", ARENA, envelope(tasks=True))
        await server.notify("notifications/brunna/drain", {"v": 1})
        refused = await server.call("invoke_arena", ARENA, envelope(tasks=True))
        assert refused["isError"] and "newer version" in refused["content"][0]["text"]
        # It finishes the task it holds, then leaves.
        assert await server.exited_within(60) == 0
    finally:
        server.kill()
    row = sqlite3.connect(tmp_path / "d.sqlite").execute("SELECT status FROM jobs WHERE job_id = ?",
                                                        (held["taskId"],)).fetchone()
    assert row == ("done",)


@pytest.mark.asyncio
async def test_a_task_whose_server_ended_first_has_failed():
    import time

    from app.mcp_tasks import JobTasks
    from app.services.jobs import LOST_AFTER_S, Jobs

    async def wait(seconds: float):
        await asyncio.sleep(seconds)

    here = Jobs({"wait": wait})
    job = await here.start("wait", {"seconds": 30})
    later = time.time() + LOST_AFTER_S + 1
    task = await JobTasks(Jobs({"wait": wait}, clock=lambda: later)).describe(job["job_id"])
    await here.close()
    assert task.status == "failed" and "ended before it finished" in task.error["message"]
