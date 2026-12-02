"""Every provider's client gives up on a call that stops sending, instead of
waiting for good (LangChain passes timeout=None, which the SDKs read as no
limit). Each client talks to a local server that sends the start of a
streamed reply, then nothing, with the connection left open."""

import asyncio
import http.server
import json
import threading
import time

import pytest
from langchain_core.messages import HumanMessage

from app.llm.providers import AnthropicProvider, CallTimeout, GoogleProvider, OpenAIProvider, XAIProvider, unstreamed

OPENAI_CHUNK = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "The answer begins"},
                             "finish_reason": None}]}
ANTHROPIC_EVENTS = [
    ("message_start", {"type": "message_start", "message": {
        "id": "m", "type": "message", "role": "assistant", "model": "m", "content": [], "stop_reason": None,
        "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 0}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "text_delta", "text": "The answer begins"}}),
]


class _Stalling(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests = 0
    silent = False
    release = threading.Event()

    def do_POST(self):
        type(self).requests += 1
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if type(self).silent:
            self.release.wait(30)  # never answers
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if "/messages" in self.path:
            body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in ANTHROPIC_EVENTS)
        else:
            body = f"data: {json.dumps(OPENAI_CHUNK)}\n\n"
        self.wfile.write(body.encode())
        self.wfile.flush()
        self.release.wait(30)  # stops sending, connection open

    def log_message(self, *_args):
        pass


@pytest.fixture
def server():
    _Stalling.requests = 0
    _Stalling.silent = False
    _Stalling.release.clear()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stalling)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    _Stalling.release.set()
    httpd.shutdown()


SHORT = CallTimeout(read=0.5, connect=0.5)
CASES = {
    "openai": (lambda: OpenAIProvider(SHORT), "gpt-5.4", "OPENAI_BASE_URL", "/v1"),
    "xai": (lambda: XAIProvider(catalog=lambda: {}, timeout=SHORT), "grok-4.7", "XAI_API_BASE", "/v1"),
    "anthropic": (lambda: AnthropicProvider(catalog=lambda: {}, timeout=SHORT), "claude-sonnet-5", "ANTHROPIC_BASE_URL", ""),
}


@pytest.mark.parametrize("family", CASES)
def test_a_stream_that_stops_mid_reply_ends_in_an_error(family, server, monkeypatch):
    provider, model_id, env, path = CASES[family]
    monkeypatch.setenv(env, server + path)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_URL", raising=False)
    llm = provider().create(model_id, "test-key")
    started, received = time.monotonic(), []
    with pytest.raises(Exception, match="(?i)timed? ?out"):
        for chunk in llm.stream([HumanMessage(content="Q?")]):
            received.append(chunk.content)
    assert time.monotonic() - started < 10
    assert "The answer begins" in "".join(str(c) for c in received)
    # A stream that broke off is not sent again (it would be billed again).
    assert _Stalling.requests == 1


def test_google_gets_a_deadline_for_the_whole_call():
    # google-genai can't be pointed at a local server from here; check the
    # deadline it is built with (it also sends it as X-Server-Timeout).
    llm = GoogleProvider(SHORT).create("gemini-3.8-flash", "test-key")
    assert llm.timeout == SHORT.read



@pytest.mark.parametrize("family", CASES)
def test_a_request_that_gets_no_answer_is_sent_three_times_by_the_sdk(family, server, monkeypatch):
    # Why unstreamed() gives up before the client does: a call without
    # streaming gets nothing until its answer is complete.
    provider, model_id, env, path = CASES[family]
    monkeypatch.setenv(env, server + path)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_URL", raising=False)
    _Stalling.silent = True
    with pytest.raises(Exception):
        provider().create(model_id, "test-key").invoke([HumanMessage(content="Q?")])
    assert _Stalling.requests == 3


@pytest.mark.asyncio
async def test_an_unstreamed_call_is_given_up_once_before_the_client_resends_it(server, monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", server + "/v1")
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    _Stalling.silent = True
    timeout = CallTimeout(read=1.5, connect=0.5)
    llm = OpenAIProvider(timeout).create("gpt-5.4", "test-key")
    with pytest.raises(TimeoutError, match="gpt-5.4 gave no answer"):
        await unstreamed(llm.ainvoke([HumanMessage(content="Q?")]), "gpt-5.4", timeout)
    await asyncio.sleep(1.5)  # past the client's own limit: it would have sent it again by now
    assert _Stalling.requests == 1
