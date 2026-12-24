"""A streamed reply whose connection dies is completed from the copy OpenAI
and xAI keep under its id. A local server plays the provider: it breaks the
stream off and then answers GET for the stored reply."""

import http.server
import json
import threading
import time

import pytest
from langchain_core.messages import HumanMessage

from app.llm.providers import CallTimeout, KeepAlive, OpenAIProvider, XAIProvider
from app.llm.recovery import Recovery
from app.services.chat import STALL_SECONDS

USAGE = {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 40,
         "output_tokens_details": {"reasoning_tokens": 10}, "total_tokens": 1240}
SEARCH = {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "q"}}
CITATION = {"type": "url_citation", "url": "https://example.org/", "title": "T", "start_index": 0, "end_index": 3}
TEXT = "Red, because of the light."


def _message(text=TEXT, annotations=(CITATION,)):
    return {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": list(annotations)}]}


def _response(status, output=(), **more):
    return {"id": "resp_1", "object": "response", "created_at": 0, "model": "m", "status": status,
            "output": list(output), "usage": USAGE if status == "completed" else None, "parallel_tool_calls": True,
            "tool_choice": "auto", "tools": [], **more}


FINISHED = _response("completed", [SEARCH, _message()])
_at = {"item_id": "msg_1", "output_index": 1, "content_index": 0}
EVENTS = [
    {"type": "response.created", "response": _response("in_progress")},
    {"type": "response.output_item.added", "output_index": 0, "item": SEARCH},
    {"type": "response.output_item.done", "output_index": 0, "item": SEARCH},
    {"type": "response.output_item.added", "output_index": 1,
     "item": {**_message(), "status": "in_progress", "content": []}},
    {"type": "response.output_text.delta", "delta": "Red, bec", "logprobs": [], **_at},
    {"type": "response.output_text.delta", "delta": "ause of the light.", "logprobs": [], **_at},
    {"type": "response.output_text.annotation.added", "annotation_index": 0, "annotation": CITATION, **_at},
    {"type": "response.output_text.done", "text": TEXT, "logprobs": [], **_at},
    {"type": "response.output_item.done", "output_index": 1, "item": _message()},
    {"type": "response.completed", "response": FINISHED},
]
for number, event in enumerate(EVENTS):
    event["sequence_number"] = number


class _Provider(http.server.BaseHTTPRequestHandler):
    """Streams the first `sends` events, then closes the connection (or,
    `silent`, leaves it open). `stored` is what each GET answers in turn: a
    response, or an HTTP status; the last one repeats."""

    protocol_version = "HTTP/1.1"
    sends = len(EVENTS)
    silent = False
    stored: list = []
    calls: list = []
    release = threading.Event()

    def do_POST(self):
        self.calls.append(("POST", self.path))
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for event in EVENTS[:self.sends]:
            data = f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()
        if self.sends == len(EVENTS):
            self.wfile.write(b"0\r\n\r\n")
            return
        if self.silent:
            self.release.wait(30)
        self.close_connection = True  # no last chunk: the reply broke off

    def do_GET(self):
        self.calls.append(("GET", self.path))
        answer = self.stored.pop(0) if len(self.stored) > 1 else self.stored[0]
        self._json(answer if isinstance(answer, int) else 200,
                   {"error": {"message": "no"}} if isinstance(answer, int) else answer)

    def do_DELETE(self):
        self.calls.append(("DELETE", self.path))
        self._json(200, {"id": "resp_1", "deleted": True})

    def _json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


QUICK = Recovery(wait=1.0, first_pause=0.01, longest_pause=0.02)
SHORT = CallTimeout(read=0.5, connect=0.5)
FAMILIES = {
    "openai": lambda: OpenAIProvider(SHORT, recovery=QUICK).create("gpt-5.4", "k"),
    "xai": lambda: XAIProvider(catalog=lambda: {}, timeout=SHORT, recovery=QUICK).create("grok-4.7", "k"),
}


@pytest.fixture(params=FAMILIES)
def llm(request, monkeypatch):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    _Provider.sends, _Provider.silent, _Provider.stored, _Provider.calls = len(EVENTS), False, [404], []
    _Provider.release.clear()
    base = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
    monkeypatch.setenv("OPENAI_BASE_URL", base)
    monkeypatch.setenv("XAI_API_BASE", base)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    yield FAMILIES[request.param]()
    _Provider.release.set()
    httpd.shutdown()


async def _read(llm, how):
    out = None
    if how == "sync":
        for chunk in llm.stream([HumanMessage(content="Colour?")]):
            out = chunk if out is None else out + chunk
    else:
        async for chunk in llm.astream([HumanMessage(content="Colour?")]):
            out = chunk if out is None else out + chunk
    return out


def _deleted():
    """The delete runs after the reply is handed over."""
    deadline = time.monotonic() + 5
    while "DELETE" not in _methods() and time.monotonic() < deadline:
        time.sleep(0.005)
    return "DELETE" in _methods()


def _methods():
    return [method for method, _path in _Provider.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["sync", "async"])
async def test_a_reply_that_broke_off_is_completed_as_if_it_had_streamed(llm, how):
    whole = await _read(llm, how)
    assert _deleted() and whole.text == TEXT and whole.usage_metadata["output_tokens"] == 40
    # Broken off after each event in turn: before a word, mid-sentence,
    # before its citation, before the final usage.
    for sends in range(1, len(EVENTS)):
        _Provider.sends, _Provider.calls = sends, []
        _Provider.stored = [404, _response("in_progress"), FINISHED]  # xAI: 404 until it is finished
        completed = await _read(llm, how)
        assert completed.content == whole.content, sends
        assert completed.usage_metadata == whole.usage_metadata, sends
        # Asked once: the provider isn't paid for a second answer.
        assert _deleted() and _methods() == ["POST", "GET", "GET", "GET", "DELETE"], sends


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["sync", "async"])
async def test_a_connection_that_goes_silent_is_recovered_too(llm, how):
    _Provider.sends, _Provider.silent, _Provider.stored = 5, True, [FINISHED]
    assert (await _read(llm, how)).text == TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["sync", "async"])
async def test_a_finished_reply_is_not_left_at_the_provider(llm, how):
    await _read(llm, how)
    assert _deleted()
    assert _Provider.calls == [("POST", "/v1/responses"), ("DELETE", "/v1/responses/resp_1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["sync", "async"])
async def test_a_reply_the_provider_never_finished_fails_with_the_original_error(llm, how):
    _Provider.sends = 5
    with pytest.raises(Exception, match="(?i)connection"):
        await _read(llm, how)
    assert _methods().count("POST") == 1 and "DELETE" not in _methods()


def test_a_refused_key_ends_the_wait_at_once(llm):
    _Provider.sends, _Provider.stored = 5, [401]
    with pytest.raises(Exception, match="(?i)connection"):
        list(llm.stream([HumanMessage(content="Colour?")]))
    assert _methods() == ["POST", "GET"]


def test_a_stored_answer_with_other_text_is_not_glued_on(llm):
    _Provider.sends, _Provider.stored = 5, [_response("completed", [SEARCH, _message("Blue.")])]
    with pytest.raises(Exception, match="resp_1 doesn't continue"):
        list(llm.stream([HumanMessage(content="Colour?")]))
    assert "DELETE" not in _methods()  # still there to be read


def test_a_reply_that_failed_at_the_provider_says_why(llm):
    failed = _response("failed", error={"code": "server_error", "message": "The model broke."})
    _Provider.sends, _Provider.stored = 5, [failed]
    with pytest.raises(ValueError, match="The model broke"):
        list(llm.stream([HumanMessage(content="Colour?")]))


def test_recovery_ends_before_the_turn_gives_the_reply_up():
    keep = KeepAlive()
    assert keep.idle + keep.interval * keep.count + Recovery().wait + Recovery().call_timeout < STALL_SECONDS


def test_langchains_own_limit_doesnt_cut_an_async_reply_short(llm):
    # 120 s by default: shorter than a reasoning model's silence, or a fetch.
    assert llm.stream_chunk_timeout is None
