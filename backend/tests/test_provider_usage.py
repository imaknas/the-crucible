"""What a reply is billed for, as each provider counts it: a streamed reply's
tokens counted once, and the web searches each provider bills."""

import http.server
import json
import threading

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.llm.providers import AnthropicProvider, GoogleProvider, OpenAIProvider, XAIProvider, billed_searches

USAGE = {"prompt_tokens": 885, "completion_tokens": 2308, "total_tokens": 3193}


def _chunk(delta, finish=None, usage=None, choices=True):
    body = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "gpt-6.2-sol",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}] if choices else []}
    if usage:
        body["usage"] = usage
    return body


# The totals on the last content chunk and again on the usage chunk, as
# OpenAI's stream gave them for gpt-6.2-sol; and the documented form, once.
TWICE = [_chunk({"role": "assistant", "content": "Red"}), _chunk({}, "stop", USAGE), _chunk({}, usage=USAGE, choices=False)]
ONCE = [_chunk({"role": "assistant", "content": "Red"}), _chunk({}, "stop"), _chunk({}, usage=USAGE, choices=False)]


class _Streaming(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    chunks: list = []

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = "".join(f"data: {json.dumps(c)}\n\n" for c in self.chunks) + "data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *_args):
        pass


@pytest.fixture
def server(monkeypatch):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Streaming)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{httpd.server_address[1]}/v1")
    yield
    httpd.shutdown()


@pytest.mark.parametrize("chunks", [TWICE, ONCE], ids=["totals twice", "totals once"])
def test_a_streamed_openai_reply_counts_its_usage_once(server, chunks):
    _Streaming.chunks = chunks
    llm = OpenAIProvider().create("gpt-6.2-sol", api_key="k")
    merged = None
    for chunk in llm.stream([HumanMessage(content="Colour?")]):
        merged = chunk if merged is None else merged + chunk
    assert merged.content == "Red"
    assert merged.usage_metadata["input_tokens"] == 885
    assert merged.usage_metadata["output_tokens"] == 2308


@pytest.mark.asyncio
async def test_an_async_stream_counts_its_usage_once(server):
    _Streaming.chunks = TWICE
    llm = OpenAIProvider().create("gpt-6.2-sol", api_key="k")
    merged = None
    async for chunk in llm.astream([HumanMessage(content="Colour?")]):
        merged = chunk if merged is None else merged + chunk
    assert merged.usage_metadata["input_tokens"] == 885


def _search(kind):
    return {"type": "web_search_call", "id": "ws", "status": "completed", "action": {"type": kind}}


def test_each_provider_counts_the_searches_its_bill_counts():
    steps = [_search("search"), _search("search"), _search("open_page"), _search("find_in_page"),
             {"type": "text", "text": "Answer"}]
    # OpenAI bills search actions only; xAI every search step.
    assert OpenAIProvider().billed_searches(AIMessage(content=steps)) == 2
    assert XAIProvider(catalog=lambda: {}).billed_searches(AIMessage(content=steps)) == 4
    claude = AIMessage(content=[{"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}},
                                {"type": "server_tool_use", "id": "s2", "name": "code_execution", "input": {}},
                                {"type": "text", "text": "Answer"}])
    assert AnthropicProvider(catalog=lambda: {}).billed_searches(claude) == 1
    gemini = AIMessage(content="Answer", response_metadata={"grounding_metadata": {"web_search_queries": ["a", "b"]}})
    assert GoogleProvider().billed_searches(gemini) == 2
    # A reply that searched nothing, and a model nobody knows.
    assert OpenAIProvider().billed_searches(AIMessage(content="Answer")) == 0
    assert billed_searches(AIMessage(content=steps), "grok-4.7") == 4
    assert billed_searches(AIMessage(content=steps), "gpt-6.2-sol-2026-11-01") == 2
    assert billed_searches(AIMessage(content=steps), "no-such-model") == 0
