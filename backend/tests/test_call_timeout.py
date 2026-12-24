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

from app.llm.providers import AnthropicProvider, CallTimeout, GoogleProvider, KeepAlive, OpenAIProvider, XAIProvider, unstreamed
from app.llm.recovery import Recovery

RESPONSES_EVENTS = [  # OpenAI and xAI
    {"type": "response.created", "sequence_number": 0, "response": {
        "id": "resp_1", "object": "response", "created_at": 0, "model": "m", "status": "in_progress", "output": [],
        "parallel_tool_calls": True, "tool_choice": "auto", "tools": []}},
    {"type": "response.output_text.delta", "sequence_number": 1, "item_id": "msg_1", "output_index": 0,
     "content_index": 0, "delta": "The answer begins", "logprobs": []},
]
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
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in RESPONSES_EVENTS)
        self.wfile.write(body.encode())
        self.wfile.flush()
        self.release.wait(30)  # stops sending, connection open

    def do_GET(self):  # the reply was never finished: nothing to fetch
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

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
BRIEF = Recovery(wait=0.3, first_pause=0.1)
CASES = {
    "openai": (lambda: OpenAIProvider(SHORT, recovery=BRIEF), "gpt-5.4", "OPENAI_BASE_URL", "/v1"),
    "xai": (lambda: XAIProvider(catalog=lambda: {}, timeout=SHORT, recovery=BRIEF), "grok-4.7", "XAI_API_BASE", "/v1"),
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


PROBED = {
    "openai": lambda keep: OpenAIProvider(keep_alive=keep).create("gpt-5.4", "test-key"),
    "xai": lambda keep: XAIProvider(catalog=lambda: {}, keep_alive=keep).create("grok-4.7", "test-key"),
}


def _socket_options(client):
    return getattr(getattr(client._client._transport, "_pool", None), "_socket_options", None)


@pytest.mark.parametrize("family", PROBED)
def test_a_dead_connection_is_noticed_and_a_short_outage_survived(family, monkeypatch):
    # xAI's client sent no probes at all: a dead connection held a paid
    # answer's call until the stall limit.
    monkeypatch.setattr("urllib.request.getproxies", dict)
    keep = KeepAlive()
    assert keep.interval * keep.count >= 180  # langchain-openai's 30 s lost replies
    assert keep.idle + keep.interval * keep.count <= 600
    llm = PROBED[family](keep)
    for client in (llm.root_client, llm.root_async_client):
        assert _socket_options(client) == keep.socket_options()
        # The SDK's time limits still go with each request.
        assert (client.timeout.connect, client.timeout.read) == (10.0, 1800.0)
    names = {value for _level, _name, value in keep.socket_options()}
    assert {keep.idle, keep.interval, keep.count} <= names


@pytest.mark.parametrize("family", PROBED)
def test_behind_a_proxy_the_sdks_own_client_is_kept(family, monkeypatch):
    # A client given socket options would go around the proxy.
    monkeypatch.setattr("urllib.request.getproxies", lambda: {"https": "http://proxy.test:3128"})
    assert not _socket_options(PROBED[family](KeepAlive()).root_client)


def _google_clients(monkeypatch, proxies):
    monkeypatch.setattr("urllib.request.getproxies", lambda: proxies)
    api = GoogleProvider(keep_alive=KeepAlive()).create("gemini-3.8-flash", "test-key").client._api_client
    return api._httpx_client, api._async_httpx_client


def test_geminis_connections_are_probed_too(monkeypatch):
    # It had no probes: a connection that died before the first word was
    # noticed after half an hour.
    sync, asynchronous = _google_clients(monkeypatch, {})
    options = KeepAlive().socket_options()
    assert sync._transport.sync._pool._socket_options == options

    async def of_this_loop():
        transport = asynchronous._transport.asynchronous
        assert transport is asynchronous._transport.asynchronous
        return transport

    # An async connection can't be used from another event loop.
    first, second = asyncio.run(of_this_loop()), asyncio.run(of_this_loop())
    assert first is not second
    assert first._pool._socket_options == second._pool._socket_options == options


def test_gemini_behind_a_proxy_keeps_the_sdks_own_client(monkeypatch):
    for client in _google_clients(monkeypatch, {"https": "http://proxy.test:3128"}):
        assert not hasattr(client._transport, "sync")


@pytest.mark.asyncio
async def test_gemini_replies_stream_through_the_probed_connections(monkeypatch):
    monkeypatch.setattr("urllib.request.getproxies", dict)
    llm = GoogleProvider(SHORT).create("gemini-3.8-flash", "test-key")
    seen = []
    transport = llm.client_args["transport"]
    transport.sync = _Canned(seen, "sync")
    transport._by_loop[asyncio.get_running_loop()] = _Canned(seen, "asynchronous")
    assert "".join(c.text for c in llm.stream([HumanMessage(content="Q?")])) == "Hi"
    assert "".join([c.text async for c in llm.astream([HumanMessage(content="Q?")])]) == "Hi"
    assert seen == ["sync", "asynchronous"]


class _Canned:
    """Answers a Gemini request without a network."""

    def __init__(self, seen, name):
        self.seen, self.name = seen, name

    def handle_request(self, _request):
        import httpx

        self.seen.append(self.name)
        body = {"candidates": [{"content": {"role": "model", "parts": [{"text": "Hi"}]}, "finishReason": "STOP"}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=f"data: {json.dumps(body)}\n\n".encode())

    async def handle_async_request(self, request):
        return self.handle_request(request)
