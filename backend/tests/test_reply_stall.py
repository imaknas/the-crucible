"""A reply that stops arriving after it began fails the turn instead of
holding it for good (xAI, 2026-12-02: a synthesis streamed about 1 MB, then
nothing, the connection left open). The long silence before a reasoning
model's first word is not a stall. Real graph and checkpointer, fake LLM."""

import asyncio
import os
import threading
import time
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

from app.llm import CallableModelFactory, use_model_factory
from app.services.arena import open_graph
from app.services.chat import ReplyStalled, stream_turn
from tests.storage_helpers import point

RELEASE = threading.Event()


class _Model(FakeListChatModel):
    """Thinks for ``think`` seconds, sends its first piece, then hangs (in
    the worker thread, as a provider's client would) until released."""

    think: float = 0.0
    hang: bool = True

    def _stream(self, messages, *args, **kwargs):
        yield ChatGenerationChunk(message=AIMessageChunk(content=""))  # the role, before any thinking
        # Reasoning that shows no text (an Anthropic thinking block), then a
        # long silence: still thinking, not stalled.
        yield ChatGenerationChunk(message=AIMessageChunk(content=[{"type": "thinking", "thinking": "Hmm."}]))
        time.sleep(self.think)
        yield ChatGenerationChunk(message=AIMessageChunk(content="The answer begins"))
        if self.hang:
            RELEASE.wait(30)
        yield ChatGenerationChunk(message=AIMessageChunk(content=" and ends."))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    RELEASE.clear()
    point(monkeypatch, db_path=str(tmp_path / "stall.sqlite"))
    with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}):
        yield
    RELEASE.set()


async def _run(model, stall):
    tokens = []
    with use_model_factory(CallableModelFactory(lambda _m, _t: model)):
        async with open_graph() as graph_app:
            async for event in stream_turn(graph_app, "t", None, message="Q?", model="gpt-5.4", stall_seconds=stall):
                if event["type"] == "token":
                    tokens.append(event["token"])
    return "".join(tokens)


@pytest.mark.asyncio
async def test_a_reply_that_stops_after_it_began_fails_the_turn():
    started = time.monotonic()
    with pytest.raises(ReplyStalled, match="stopped sending its reply"):
        await asyncio.wait_for(_run(_Model(responses=["x"]), stall=0.5), 20)
    assert time.monotonic() - started < 10
    RELEASE.set()  # the provider's thread; the turn didn't wait for it


@pytest.mark.asyncio
async def test_a_long_wait_for_the_first_word_is_not_a_stall():
    text = await asyncio.wait_for(_run(_Model(responses=["x"], think=1.5, hang=False), stall=0.5), 20)
    assert text == "The answer begins and ends."
