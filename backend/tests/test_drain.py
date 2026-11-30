"""brunna's drain notice (services/drain.py): a real stdio server takes no
new jobs, finishes what it holds, and exits by itself with status 0, at
once when idle (brunna's check allows 30 s)."""

import asyncio
import json
import os
import sys

import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}


class _Server:
    """A stdio MCP server spoken to in raw JSON-RPC, as brunna does."""

    def __init__(self, proc):
        self.proc, self.next_id = proc, 0

    @classmethod
    async def start(cls, tmp_path, delay="0.01"):
        env = {**os.environ, **KEYS, "CRUCIBLE_FAKE_LLM": "1", "CRUCIBLE_FAKE_LLM_DELAY": delay,
               "DATABASE_PATH": str(tmp_path / "d.sqlite"), "UPLOAD_DIR": str(tmp_path / "u"),
               "CHROMA_DIR": str(tmp_path / "c")}
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.mcp_server", cwd=BACKEND, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        server = cls(proc)
        await server.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "test", "version": "0"}})
        await server.notify("notifications/initialized")
        return server

    async def notify(self, method, params=None):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n").encode())
        await self.proc.stdin.drain()

    async def request(self, method, params):
        self.next_id += 1
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                                           "params": params}) + "\n").encode())
        await self.proc.stdin.drain()
        while True:
            line = await asyncio.wait_for(self.proc.stdout.readline(), 60)
            message = json.loads(line)
            if message.get("id") == self.next_id:
                return message

    async def call(self, tool, arguments):
        return (await self.request("tools/call", {"name": tool, "arguments": arguments}))["result"]

    async def exited_within(self, seconds):
        try:
            return await asyncio.wait_for(self.proc.wait(), seconds)
        except asyncio.TimeoutError:
            return None

    def kill(self):
        if self.proc.returncode is None:
            self.proc.kill()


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
