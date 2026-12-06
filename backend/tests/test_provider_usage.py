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


def _response(status, output=(), usage=None):
    return {"id": "resp_1", "object": "response", "created_at": 0, "model": "gpt-6.2-astra", "status": status,
            "output": list(output), "usage": usage, "parallel_tool_calls": True, "tool_choice": "auto", "tools": []}


SEARCH = {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "q"}}
MESSAGE = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
           "content": [{"type": "output_text", "text": "Red", "annotations": []}]}
RESPONSES_USAGE = {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 40,
                   "output_tokens_details": {"reasoning_tokens": 10}, "total_tokens": 1240}
# A web-search turn on the Responses API: the usage comes once, on response.completed.
RESPONSES = [
    {"type": "response.created", "sequence_number": 0, "response": _response("in_progress")},
    {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": SEARCH},
    {"type": "response.output_item.done", "sequence_number": 2, "output_index": 0, "item": SEARCH},
    {"type": "response.output_item.added", "sequence_number": 3, "output_index": 1,
     "item": {**MESSAGE, "status": "in_progress", "content": []}},
    {"type": "response.content_part.added", "sequence_number": 4, "item_id": "msg_1", "output_index": 1,
     "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}},
    {"type": "response.output_text.delta", "sequence_number": 5, "item_id": "msg_1", "output_index": 1,
     "content_index": 0, "delta": "Red", "logprobs": []},
    {"type": "response.output_text.done", "sequence_number": 6, "item_id": "msg_1", "output_index": 1,
     "content_index": 0, "text": "Red", "logprobs": []},
    {"type": "response.output_item.done", "sequence_number": 7, "output_index": 1, "item": MESSAGE},
    {"type": "response.completed", "sequence_number": 8, "response": _response("completed", [SEARCH, MESSAGE], RESPONSES_USAGE)},
]


def test_a_responses_stream_keeps_its_content_and_its_single_usage(server):
    """The web-search path (Responses API) gave its usage once and was counted
    right: the wrapper leaves its content blocks and usage as they were."""
    from langchain_openai import ChatOpenAI

    _Streaming.chunks = RESPONSES

    def merged(llm):
        out = None
        for chunk in llm.stream([HumanMessage(content="Colour?")]):
            out = chunk if out is None else out + chunk
        return out

    plain = merged(ChatOpenAI(model="gpt-6.2-astra", api_key="k", use_responses_api=True))
    ours = merged(_responses_model())
    assert any(isinstance(b, dict) and b.get("type") == "web_search_call" for b in plain.content)
    assert plain.usage_metadata["input_tokens"] == 1200
    assert ours.usage_metadata == plain.usage_metadata
    assert ours.content == plain.content
    assert OpenAIProvider().billed_searches(ours) == 1


def _responses_model():
    from app.llm.providers import _caching_chat_openai

    return _caching_chat_openai()(model="gpt-6.2-astra", api_key="k", use_responses_api=True)
