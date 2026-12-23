"""What a turn sends is refused when it is too long, or sent whole: a model
that reads part of a file answers as if it had read all of it."""

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.core import database as db
from app.services import debate as debate_svc
from app.services.arena import run_arena
from app.services.chat import MAX_PROMPT_CHARS, build_turn_input
from app.services.documents import MAX_ATTACHED_CHARS
from app.services.graph import sanitize_messages
from app.services.runs import resolve_fork_point
from app.services.uploads import read_documents
from tests.test_live_runs import client  # noqa: F401  (fixture)
from tests.test_thread_documents import SEEN, _system_prompts, _turn, graph_app, isolated_db  # noqa: F401

LONG = {"rows.txt": "x" * 119_000 + " the last line", "notes.md": "y" * 60_000 + " the end"}
TOO_LONG = {"big.txt": "x" * MAX_ATTACHED_CHARS, "small.md": "y" * 10}


async def _events(gen):
    return [e async for e in gen]


@pytest.mark.asyncio
async def test_attachments_over_100_000_characters_reach_the_model_whole(graph_app):  # noqa: F811
    parent = await resolve_fork_point(graph_app, "t-long")
    await _turn(graph_app, "t-long", parent, "Review these.", LONG)
    (prompt,) = _system_prompts()
    assert "the last line" in prompt and "the end" in prompt and "TRUNCATED" not in prompt


@pytest.mark.asyncio
async def test_an_arena_turn_refuses_documents_that_are_too_long_before_any_model(graph_app):  # noqa: F811
    with pytest.raises(ValueError, match=r"400,010 characters together \(big.txt 400,000, small.md 10\).*400,000"):
        await _events(run_arena(graph_app, "Review these.", models=["gpt-5.4"], thread_id="t-big", documents=TOO_LONG))
    assert not SEEN and db.ThreadDocumentStore().load("t-big") == {}


@pytest.mark.asyncio
async def test_files_already_kept_for_the_thread_have_the_same_limit(graph_app):  # noqa: F811
    db.ThreadDocumentStore().save("t-kept", TOO_LONG)
    events = await _events(run_arena(graph_app, "Review these.", models=["gpt-5.4"], thread_id="t-kept", document_names=list(TOO_LONG)))
    assert any("400,010 characters" in (e.get("error") or "") for e in events if e["type"] == "end")
    assert not SEEN


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["sent", "kept"])
async def test_a_debate_refuses_them_before_its_first_round(graph_app, how):  # noqa: F811
    policy = {"max_rounds": 1, "convergence_threshold": None, "llm_judge": None, "mode": "all"}
    session = debate_svc.create_session("t-deb", ["gpt-5.4", "claude-sonnet-5"], policy)
    if how == "kept":
        db.ThreadDocumentStore().save("t-deb", TOO_LONG)
    given = {"documents": TOO_LONG} if how == "sent" else {"document_names": list(TOO_LONG)}
    events = await _events(debate_svc.run_debate(graph_app, session["session_id"], "Debate it.", {}, **given))
    assert [e["type"] for e in events] == ["error"] and "400,010 characters" in str(events[0])
    assert not SEEN and db.get_debate_session(session["session_id"])["status"] == "pending"


@pytest.mark.asyncio
async def test_a_message_that_is_too_long_is_refused_not_cut(graph_app):  # noqa: F811
    with pytest.raises(ValueError, match="100,001 characters; the limit is 100,000"):
        await _events(run_arena(graph_app, "x" * (MAX_PROMPT_CHARS + 1), models=["gpt-5.4"], thread_id="t-msg"))
    assert not SEEN


def test_rest_and_the_socket_refuse_them_too(client):  # noqa: F811
    turn = {"model": "gpt-5.4", "message": "Review."}
    for extra, says in (({"documents": TOO_LONG}, "400,010 characters"),
                        ({"message": "x" * (MAX_PROMPT_CHARS + 1)}, "the limit is 100,000")):
        response = client.post("/chat", json={**turn, "thread_id": "t-rest", **extra})
        assert response.status_code == 400 and says in response.json()["detail"]
        with client.websocket_connect("/ws/t-ws") as ws:
            ws.send_json({**turn, **extra})
            while (frame := ws.receive_json())["type"] == "attached":
                pass
            assert frame["type"] == "error" and says in frame["message"]


def test_a_prompt_the_app_writes_is_not_cut():
    # A synthesis of three long answers is over a person's message limit.
    prompt = "a" * 150_000 + " the third answer"
    turn = build_turn_input({}, message=prompt, model="gpt-5.4", turn_kind="synthesis")
    assert turn["messages"][0].content == prompt
    assert sanitize_messages(turn["messages"])[-1].content == prompt


def test_what_no_call_can_hold_is_left_out_with_a_notice():
    notices = []
    history = [HumanMessage("a" * 700_000), AIMessage(content="b" * 700_000), HumanMessage("Now?")]
    sent = sanitize_messages(history, prune_history=False, notices=notices)
    assert sent[-1].content == "Now?" and "oldest message" in notices[0]

    notices = []
    sanitize_messages([SystemMessage("s" * 1_300_000), HumanMessage("Now?")], notices=notices)
    assert "1,300,000 characters was cut" in notices[0]


def test_two_attachments_with_one_name_are_refused(tmp_path):
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "plan.md").write_text(folder)
    with pytest.raises(ValueError, match="Two attachments are named plan.md"):
        read_documents([str(tmp_path / "a/plan.md"), str(tmp_path / "b/plan.md")])
