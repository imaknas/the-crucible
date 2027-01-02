"""Gemini answers asked to think hard are written in the background at Google:
one stream to the caller, whatever happens to the connection. A local server
plays Google: it breaks the stream off and answers GET with the rest."""

import gc
import http.server
import json
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.llm.providers import CallTimeout, GoogleProvider, KeepAlive
from app.llm.recovery import Recovery
from app.services.message_format import message_sources, reply_incomplete

MODEL, LIMIT = "gemini-4-carbon", 131_072
USAGE = {"total_input_tokens": 1200, "total_output_tokens": 30, "total_thought_tokens": 900, "total_cached_tokens": 0,
         "total_tokens": 2130, "total_tool_use_tokens": 0}
CITED = [{"type": "url_citation", "url": "https://example.org/", "title": "T", "start_index": 0, "end_index": 3}]
TEXT = "Red, because of the light."


def _status(**more):
    return {"event_type": "interaction.status_update", "interaction_id": "v1_a", "status": "in_progress", **more}


def _finished(status="completed"):
    return {"event_type": "interaction.completed",
            "interaction": {"id": "v1_a", "object": "interaction", "status": status, "model": MODEL, "usage": USAGE}}


# As Google sends them: only some events carry an id to take the stream up from.
EVENTS = [
    {"event_type": "interaction.created",
     "interaction": {"id": "v1_a", "object": "interaction", "status": "in_progress", "model": MODEL}},
    _status(),
    {"event_type": "step.start", "index": 0, "step": {"type": "thought"}},
    {"event_type": "step.delta", "index": 0, "event_id": "e1", "delta": {"type": "thought_signature", "signature": "c2ln"}},
    {"event_type": "step.stop", "index": 0},
    {"event_type": "step.start", "index": 1, "step": {"type": "model_output"}},
    {"event_type": "step.delta", "index": 1, "event_id": "e2", "delta": {"type": "text", "text": "Red, bec"}},
    _status(),
    {"event_type": "step.delta", "index": 1, "event_id": "e3", "delta": {"type": "text", "text": "ause of the light."}},
    {"event_type": "step.stop", "index": 1},
    {"event_type": "step.start", "index": 2,
     "step": {"type": "google_search_call", "id": "s1", "search_type": "web_search", "arguments": {"queries": ["light"]}}},
    {"event_type": "step.stop", "index": 2},
    {"event_type": "step.delta", "index": 1, "event_id": "e4",
     "delta": {"type": "text_annotation_delta", "annotations": CITED}},
    _finished(),
]


class _Google(http.server.BaseHTTPRequestHandler):
    """Sends the first ``sends`` events and closes (``silent``: leaves the
    connection open). ``refuses`` are the statuses of the first GETs."""

    protocol_version = "HTTP/1.1"
    events, sends, silent, refuses, resumed_sends = EVENTS, len(EVENTS), False, [], None
    calls: list = []
    release = threading.Event()

    def _stream(self, events, hold=False):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for event in events:
            self.wfile.write(f"event: {event['event_type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()
        if hold:
            self.release.wait(10)
        self.close_connection = True

    def _json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
        kind = "cancel" if self.path.split("?")[0].endswith("cancel") else "create"
        self.calls.append((kind, body))
        if kind == "cancel":
            return self._json(200, {"id": "v1_a", "object": "interaction", "status": "cancelled"})
        self._stream(self.events[:self.sends], hold=self.silent)

    def do_GET(self):
        last = parse_qs(urlparse(self.path).query).get("last_event_id", [None])[0]
        self.calls.append(("get", last))
        if self.refuses:
            return self._json(self.refuses.pop(0), {"error": {"code": 1, "message": "not now"}})
        ids = [e.get("event_id") for e in self.events]
        rest = self.events[ids.index(last) + 1 if last else 0:]
        self._stream(rest[:self.resumed_sends])

    def do_DELETE(self):
        self.calls.append(("delete", None))
        self._json(200, {})

    def log_message(self, *args):
        pass


@pytest.fixture
def google(monkeypatch):
    class Handler(_Google):
        calls: list = []
        refuses: list = []
        release = threading.Event()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setattr("app.llm.providers._behind_proxy", lambda: False)
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    yield Handler
    Handler.release.set()
    server.shutdown()


class Waited:
    """A clock only the waiting moves, so that how many tries fit in it
    doesn't depend on how busy the machine is."""

    def __init__(self):
        self.now = 0.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _model(effort="high", read=5.0, wait=2.0, search=False):
    waited = Waited()
    provider = GoogleProvider(CallTimeout(read=read), KeepAlive(),
                              Recovery(wait=wait, first_pause=0.01, longest_pause=0.02,
                                       clock=waited.clock, sleep=waited.sleep))
    llm = provider.create(MODEL, "test-key", effort=effort)
    return provider.with_web_search(llm) if search else llm


def _answer(llm, prompt="Why is it red?"):
    whole = None
    for chunk in llm.stream(prompt):
        whole = chunk if whole is None else whole + chunk
    return whole


def _settled(google, kind="delete"):
    for _ in range(200):
        if any(k == kind for k, _ in google.calls):
            return [k for k, _ in google.calls]
        time.sleep(0.01)
    raise AssertionError(f"no {kind} in {google.calls}")


def _is_whole(reply):
    assert reply.text == TEXT
    assert (reply.usage_metadata["input_tokens"], reply.usage_metadata["output_tokens"]) == (1200, 930)
    assert [s["filename"] for s in message_sources(reply)] == ["https://example.org/"]
    assert reply_incomplete(AIMessage(content=reply.content, response_metadata=reply.response_metadata)) is None


def test_a_hard_question_is_answered_in_the_background_with_room_to_think(google):
    _is_whole(_answer(_model(search=True)))
    assert _settled(google) == ["create", "delete"]
    asked = google.calls[0][1]
    assert asked["background"] is True and asked["store"] is True and asked["stream"] is True
    assert asked["generation_config"] == {"max_output_tokens": LIMIT, "thinking_level": "high"}  # no sampling settings
    assert [t["type"] for t in asked["tools"]] == ["google_search"]


@pytest.mark.parametrize("sends", range(1, len(EVENTS)))
def test_a_stream_that_breaks_anywhere_is_taken_up_where_it_stopped(google, sends):
    google.sends = sends
    _is_whole(_answer(_model()))
    seen = [e["event_id"] for e in EVENTS[:sends] if e.get("event_id")]
    assert _settled(google) == ["create", "get", "delete"]
    assert google.calls[1] == ("get", seen[-1] if seen else None)


def test_it_may_break_again_and_again(google):
    google.sends, google.resumed_sends = 4, 4  # each stream reaches one more event with an id
    _is_whole(_answer(_model()))
    assert _settled(google).count("get") >= 3


def test_a_connection_that_goes_silent_is_taken_up_too(google):
    google.sends, google.silent = 7, True
    _is_whole(_answer(_model(read=0.3)))


def test_it_keeps_asking_while_google_cannot_answer(google):
    google.sends, google.refuses = 7, [503, 429, 404]
    _is_whole(_answer(_model()))


@pytest.mark.parametrize("refuses, tries", [([403], 1), ([503] * 500, 2)])
def test_what_cannot_be_taken_up_is_an_error_and_is_cancelled(google, refuses, tries):
    google.sends, google.refuses = 7, refuses
    with pytest.raises(Exception, match="(?i)connection|closed"):
        _answer(_model(wait=0.1))
    calls = _settled(google)
    assert calls.count("get") >= tries and calls[-2:] == ["cancel", "delete"]


def test_a_stream_that_never_moves_on_ends(google):
    google.sends, google.resumed_sends = 7, 0
    with pytest.raises(Exception, match="(?i)connection|closed"):
        _answer(_model(wait=0.1))


def test_an_answer_nobody_reads_to_the_end_is_cancelled(google):
    stream = _model().stream("Why?")
    while not next(stream).text:
        pass
    stream.close()
    assert _settled(google) == ["create", "cancel", "delete"]


def test_the_stored_answer_is_deleted_though_the_model_is_gone(google, monkeypatch):
    """The model closes its connections when it is collected, which is as
    soon as the answer is in: deleting waited on them and failed."""
    from app.llm import gemini_background

    forget = gemini_background.BackgroundStream._forget
    monkeypatch.setattr(gemini_background.BackgroundStream, "_forget",
                        lambda self: (time.sleep(0.2), gc.collect(), forget(self)))
    _is_whole(_answer(_model()))
    gc.collect()
    assert _settled(google) == ["create", "delete"]


def test_running_out_of_room_still_reads_as_incomplete(google):
    google.events = [*EVENTS[:5], _finished("incomplete")]
    google.sends = 6
    reply = _answer(_model())
    assert reply_incomplete(AIMessage(content=reply.content, response_metadata=reply.response_metadata))["kind"] == "no_answer"


@pytest.mark.parametrize("effort", [None, "low"])
def test_a_quick_answer_and_one_that_is_not_streamed_use_generate_content(effort):
    llm = _model(effort=effort)
    assert type(llm).__name__ == "SamplingFreeChatGoogle"
    hard = _model()
    assert not hard._use_interactions_api({})  # invoke, ainvoke and astream
    assert "max_output_tokens" not in hard._build_base_generation_config(None)


def test_only_models_that_can_write_that_long_are_asked_to():
    provider = GoogleProvider()
    assert type(provider.create("gemini-3.8-flash", "k", effort="high")).__name__ == "SamplingFreeChatGoogle"
    assert provider.create("gemini-helium", "k", effort="high").streamed_output_tokens == LIMIT


def test_a_thread_begun_on_generate_content_goes_on_in_the_background(google):
    """Earlier turns keep the shape they were stored in."""
    history = [HumanMessage("Hi"),
               AIMessage(content=["Hello.", {"type": "text", "text": "", "extras": {"signature": "c2ln"}, "index": 0}]),
               HumanMessage("Why is it red?")]
    _is_whole(_answer(_model(), history))
    steps = google.calls[0][1]["input"]
    assert "Hello." in json.dumps(steps) and "Why is it red?" in json.dumps(steps[-1])
