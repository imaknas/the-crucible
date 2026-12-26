"""A real stdio MCP server (``python -m app.mcp_server`` on a fake LLM),
spoken to in raw JSON-RPC, as brunna and other clients do."""

import asyncio
import json
import os
import sys

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}

# The per-request envelope of the 2026-07-28 protocol, which has no
# initialize handshake; ``tasks`` opts the request in to the MCP tasks
# extension.
MODERN = "2026-07-28"
TASKS = "io.modelcontextprotocol/tasks"


def envelope(tasks: bool = False):
    return {"io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS: {}}} if tasks else {},
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"}}


class StdioServer:
    def __init__(self, proc):
        self.proc, self.next_id = proc, 0

    @classmethod
    async def start(cls, tmp_path, delay="0.01", handshake=True, env=None):
        """A server on the data under ``tmp_path`` (two servers started on the
        same folder share it). ``handshake``: initialize as a client of the
        older protocols does; without it, requests carry the modern envelope.
        ``env``: more environment, such as the caller a platform names."""
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("BRUNNA_")}, **(env or {}), **KEYS, "CRUCIBLE_FAKE_LLM": "1", "CRUCIBLE_FAKE_LLM_DELAY": delay,
               "DATABASE_PATH": str(tmp_path / "d.sqlite"), "UPLOAD_DIR": str(tmp_path / "u"),
               "CHROMA_DIR": str(tmp_path / "c")}
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.mcp_server", cwd=BACKEND, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        server = cls(proc)
        if handshake:
            await server.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "test", "version": "0"}})
            await server.notify("notifications/initialized")
        return server

    async def notify(self, method, params=None):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n").encode())
        await self.proc.stdin.drain()

    async def request(self, method, params):
        """The whole JSON-RPC response: ``result`` or ``error``."""
        self.next_id += 1
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                                           "params": params}) + "\n").encode())
        await self.proc.stdin.drain()
        while True:
            line = await asyncio.wait_for(self.proc.stdout.readline(), 60)
            message = json.loads(line)
            if message.get("id") == self.next_id:
                return message

    async def call(self, tool, arguments, meta=None):
        params = {"name": tool, "arguments": arguments}
        if meta is not None:
            params["_meta"] = meta
        return (await self.request("tools/call", params))["result"]

    async def exited_within(self, seconds):
        try:
            return await asyncio.wait_for(self.proc.wait(), seconds)
        except asyncio.TimeoutError:
            return None

    def kill(self):
        if self.proc.returncode is None:
            self.proc.kill()
