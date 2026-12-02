"""A turn that never got a reply is not where the next turn continues.

A closed tab, a dropped socket or a failing model leaves the thread head on
the person's message. The next turn (and the composer after a reload) used
to continue from it, so two messages from the person reached the model as
one. Real graph and checkpointer, fake LLM.
"""

import os
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.api.history import get_history
from app.llm import CallableModelFactory, use_model_factory
from app.services.arena import open_graph, turn_start
from app.services.chat import stream_turn
from app.services.runs import resolve_fork_point
from tests.storage_helpers import point

KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}
MODEL = "gpt-5.4"
SEEN: list[str] = []


class _Model(FakeListChatModel):
    def _stream(self, messages, *args, **kwargs):
        text = "\n".join(str(m.content) for m in messages)
        SEEN.append(text)
        if "[[fail]]" in text.split("ABANDONED-MARK")[-1]:
            raise RuntimeError("model failed")
        if self.responses == ["a synthesis"]:
            raise RuntimeError("synthesizer failed")
        yield from super()._stream(messages, *args, **kwargs)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    SEEN.clear()
    point(monkeypatch, db_path=str(tmp_path / "abandoned.sqlite"))
    factory = CallableModelFactory(lambda m, _t: _Model(responses=["a synthesis" if m.startswith("gemini") else "an answer"]))
    with use_model_factory(factory), patch.dict(os.environ, KEYS):
        yield


async def _turn(graph_app, thread_id, text):
    # Where the app forks a turn nobody pointed anywhere.
    parent = (await turn_start(graph_app, thread_id)).default
    end = None
    async for event in stream_turn(graph_app, thread_id, parent, message=text, model=MODEL):
        if event["type"] == "end":
            end = event
    return parent, end


@pytest.mark.asyncio
async def test_the_next_turn_forks_from_the_last_answer_not_the_abandoned_prompt():
    async with open_graph() as graph_app:
        _, first = await _turn(graph_app, "t", "First question")
        with pytest.raises(RuntimeError):
            await _turn(graph_app, "t", "ABANDONED-MARK [[fail]]")
        parent, _ = await _turn(graph_app, "t", "Second question")

    assert parent == first["checkpoint_id"]
    assert "ABANDONED-MARK" not in SEEN[-1]
    assert "First question" in SEEN[-1] and "Second question" in SEEN[-1]


@pytest.mark.asyncio
async def test_history_points_the_composer_at_the_last_answer():
    async with open_graph() as graph_app:
        await _turn(graph_app, "t2", "First question")
        with patch("app.services.tree.load_node_positions", return_value={}):
            # The tree's node for that answer (a turn's checkpoints collapse into one).
            answered = (await get_history("t2", graph_app=graph_app))["current_checkpoint"]
            with pytest.raises(RuntimeError):
                await _turn(graph_app, "t2", "ABANDONED-MARK [[fail]]")
            history = await get_history("t2", graph_app=graph_app)

    assert history["current_checkpoint"] == answered
    assert [m["content"] for m in history["messages"]] == ["First question", "an answer"]
    # The abandoned prompt is still in the tree, as a branch of its own.
    assert any("ABANDONED-MARK" in n["metadata"].get("preview", "") for n in history["nodes"])


@pytest.mark.asyncio
async def test_a_thread_whose_only_turn_was_abandoned_restarts_from_its_root():
    async with open_graph() as graph_app:
        with pytest.raises(RuntimeError):
            root, _ = await _turn(graph_app, "t3", "ABANDONED-MARK [[fail]]")
        root = await resolve_fork_point(graph_app, "t3")
        parent, _ = await _turn(graph_app, "t3", "Fresh start")
    assert parent == root
    assert "ABANDONED-MARK" not in SEEN[-1]


@pytest.mark.asyncio
async def test_a_synthesis_that_failed_leaves_the_turns_answers_as_the_head():
    # The synthesis prompt hangs from the answers' question, not from an
    # answer: walking up from it found no reply, so the thread read as empty
    # and the next turn started from nothing.
    from app.services.arena import run_arena

    models = [MODEL, "claude-sonnet-5"]
    async with open_graph() as graph_app:
        answers, synthesis = {}, None
        async for event in run_arena(graph_app, "Q? ABANDONED-MARK", "t4", models, synthesizer="gemini-3.8-flash"):
            if event["type"] == "end":
                answers[event["model"]] = event["checkpoint_id"]
            elif event["type"] == "synthesis":
                synthesis = event
        assert synthesis["error"] and len(answers) == 2

        with patch("app.services.tree.load_node_positions", return_value={}):
            history = await get_history("t4", graph_app=graph_app)
        start = await turn_start(graph_app, "t4")

    assert [m["content"] for m in history["messages"]][:1] == ["Q? ABANDONED-MARK"]
    assert "an answer" in [m["content"] for m in history["messages"]]
    assert {m: start.parent_for(m) for m in models} == answers
