"""A reply that lacks its end, or any text, says so everywhere an answer is
shown. The call succeeded and was billed, so nothing failed: a Gemini answer
that spent its 65,536 output tokens reasoning used to read as an ordinary,
empty one."""

import json
import os
from unittest.mock import patch

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from typer.testing import CliRunner

from app.cli import app as cli_app
from app.llm import CallableModelFactory, use_model_factory
from app.services import arena, history
from app.services.message_format import reply_incomplete
from tests.storage_helpers import point

WHOLE, CUT, BLANK = "gpt-5.4", "claude-sonnet-5", "gemini-4-carbon"
KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "XAI_API_KEY")}


@pytest.mark.parametrize("content, meta, kind", [
    ("All of it.", {"finish_reason": "STOP"}, None),
    ("All of it.", {"status": "completed"}, None),
    ("All of it.", {}, None),
    ("Half of", {"finish_reason": "MAX_TOKENS"}, "cut_off"),
    ("Half of", {"finish_reason": "length"}, "cut_off"),
    ("Half of", {"stop_reason": "max_tokens"}, "cut_off"),
    ("Half of", {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}, "cut_off"),
    ("Half of", {"stop_reason": "refusal"}, "cut_off"),
    ("", {"finish_reason": "MAX_TOKENS"}, "no_answer"),
    ([{"type": "thinking", "thinking": "Hmm"}], {"stop_reason": "max_tokens"}, "no_answer"),
    ("", {"finish_reason": "SAFETY"}, "no_answer"),
    (" \n", {"finish_reason": "STOP"}, "no_answer"),
])
def test_what_a_reply_left_out_is_read_from_how_its_provider_ended_it(content, meta, kind):
    incomplete = reply_incomplete(AIMessage(content=content, response_metadata=meta))
    assert (incomplete or {}).get("kind") == kind


def test_the_message_says_why():
    def said(content, **meta):
        return reply_incomplete(AIMessage(content=content, response_metadata=meta))["message"]

    assert "output limit" in said("Half", finish_reason="MAX_TOKENS")
    assert "reasoning" in said("", finish_reason="MAX_TOKENS") and "lower reasoning effort" in said("", finish_reason="MAX_TOKENS")
    assert "safety" in said("", finish_reason="SAFETY") and "output limit" not in said("", finish_reason="SAFETY")
    assert reply_incomplete(HumanMessage(content="")) is None


class GenericFake(BaseChatModel):
    @property
    def _llm_type(self):
        return "whole"

    def _generate(self, messages, *args, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="A whole answer."))])


@pytest.fixture
def models(tmp_path, monkeypatch):
    point(monkeypatch, db_path=str(tmp_path / "incomplete.sqlite"))
    monkeypatch.setattr("app.cli._load_env", lambda: None)
    prompts = []
    replies = {
        WHOLE: AIMessage(content="A whole answer.", response_metadata={"finish_reason": "stop"}),
        CUT: AIMessage(content="An answer that stops mid", response_metadata={"stop_reason": "max_tokens"}),
        BLANK: AIMessage(content="", response_metadata={"finish_reason": "MAX_TOKENS"}),
    }

    class Model(BaseChatModel):
        model_id: str

        @property
        def _llm_type(self):
            return "canned"

        def _generate(self, messages, *args, **kwargs):
            prompts.append("\n".join(str(m.content) for m in messages))
            return ChatResult(generations=[ChatGeneration(message=replies[self.model_id].model_copy(deep=True))])

    def make(model_id, toggles=None):
        return Model(model_id=model_id)

    with use_model_factory(CallableModelFactory(make)), patch.dict(os.environ, KEYS):
        yield prompts


@pytest.mark.asyncio
async def test_every_reader_of_a_turn_says_which_answers_are_incomplete(models):
    from app.mcp_server import mcp

    async with Client(mcp) as client:
        res = (await client.call_tool("invoke_arena", {
            "prompt": "Q?", "models": [WHOLE, CUT, BLANK], "synthesizer": WHOLE,
        })).data
    by_model = {a["model"]: a for a in res["answers"]}
    assert by_model[WHOLE]["incomplete"] is None
    assert by_model[CUT]["incomplete"]["kind"] == "cut_off" and by_model[CUT]["error"] is None
    assert by_model[BLANK]["incomplete"]["kind"] == "no_answer"
    # Named in the warnings too, which a caller reads before the answers.
    assert [w for w in res["warnings"] if w.startswith("Gemini 4 Carbon: No answer")]
    assert [w for w in res["warnings"] if "Cut off" in w] and not [w for w in res["warnings"] if w.startswith("GPT-5.4: ")]
    # The synthesizer is told the cut answer has no end; the blank one isn't read.
    assert "cut off before its end" in models[-1]

    async with arena.open_graph() as g:
        tree = await history.compact_tree(g, res["thread_id"])
        kinds = {n["model"]: (n["incomplete"] or {}).get("kind") for n in tree["nodes"]
                 if n["role"] == "assistant" and n["kind"] != "synthesis"}
        path = (await history.path_at(g, res["thread_id"], by_model[CUT]["checkpoint_id"]))
    assert kinds == {WHOLE: None, CUT: "cut_off", BLANK: "no_answer"}
    assert "cut_off" in json.dumps(path, default=str)


@pytest.mark.asyncio
async def test_a_lone_empty_answer_is_an_error_that_keeps_its_thread(models):
    """It was billed, so its record stays, and the error says why."""
    from app.core import database as db
    from app.mcp_server import mcp

    async with Client(mcp) as client:
        with pytest.raises(ToolError, match="output limit") as failure:
            await client.call_tool("invoke_arena", {"prompt": "Q?", "models": [BLANK]})
    (thread_id,) = db.checkpointed_thread_ids()
    assert thread_id in str(failure.value)


@pytest.mark.asyncio
async def test_a_failed_call_is_not_taken_for_a_models_answer(models):
    """One model's call breaking (a bug here, say) left only an empty answer
    with an `error` field, which callers read as the model declining."""
    from app.mcp_server import mcp

    def broken(model_id, toggles=None):
        raise AttributeError("module has no attribute 'x'")

    ok = CallableModelFactory(lambda model_id, toggles=None: broken(model_id) if model_id == BLANK else GenericFake())
    with use_model_factory(ok):
        async with Client(mcp) as client:
            res = (await client.call_tool("invoke_arena", {"prompt": "Q?", "models": [WHOLE, BLANK], "synthesize": False})).data
    assert [a["error"] is None for a in res["answers"]].count(True) == 1
    (warning,) = [w for w in res["warnings"] if w.startswith("Gemini 4 Carbon")]
    assert "the call failed" in warning and "no attribute 'x'" in warning


def test_the_cli_prints_what_is_missing(models):
    args = ["arena", "Q?", "-m", CUT, "-m", BLANK]
    out = CliRunner().invoke(cli_app, args)
    assert "Cut off" in out.output and "No answer" in out.output
    out = CliRunner().invoke(cli_app, [*args, "--format", "json"])
    answers = json.loads(out.stdout)["answers"]
    assert answers[BLANK]["incomplete"]["kind"] == "no_answer"
