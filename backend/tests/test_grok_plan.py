"""Grok answers on the person's X subscription (llm/grok_plan.py), against a
stand-in for xAI's CLI: an executable that keeps what it was given and answers
in the program's own streaming-json form. What every plan of this kind does
(waiting its turn, pausing, being ended) is tested in test_google_plan.py."""

import asyncio
import json
import os
import re
import stat
import sys
import tomllib

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from typer.testing import CliRunner

from app.core.storage import current_storage
from app.llm.grok_plan import GrokPlan, current_grok_plan
from app.llm.plans import GROK_PLAN, PlanUnavailable, paid_by_plan, plan_refusal, plan_remark
from app.llm.program_plan import TASK_END, PlanWait
from app.llm.providers import PROVIDERS, XAIProvider
from app.services import arena, spend

MODEL = "grok-4.7"
TEXT = "Two problems: the lock, and the clock."

FAKE = '''#!{python}
import json, os, sys, time, urllib.parse
home = os.environ["HOME"]
def there(name): return os.path.exists(os.path.join(home, name))
does = json.load(open(os.path.join(home, "does.json"))) if there("does.json") else {{}}
args = sys.argv[1:]
if args == ["login"]: open(os.path.join(home, "signed-in"), "w").close(); sys.exit(0)
if args == ["logout"]: os.remove(os.path.join(home, "signed-in")); sys.exit(0)
if args == ["models"]:  # exits 0 signed in or not, as the program does
    print("You are logged in with grok.com." if there("signed-in") else "You are not authenticated.")
    print("\\nDefault model: grok-4.7\\n\\nAvailable models:\\n  * grok-4.7 (default)\\n  - grok-4.5")
    sys.exit(0)
with open(args[args.index("--prompt-file") + 1], encoding="utf-8") as f: task = f.read()
with open(os.path.join(home, "asked.jsonl"), "a") as f:
    f.write(json.dumps({{"args": args, "env": dict(os.environ), "cwd": os.getcwd(), "task": task}}) + "\\n")
kept = os.path.join(home, ".grok", "sessions", urllib.parse.quote(os.getcwd(), safe="")); os.makedirs(kept)
with open(os.path.join(kept, "prompt_history.jsonl"), "w") as f: f.write(task)
with open(os.path.join(home, ".grok", "sessions", "session_search.sqlite"), "w") as f: f.write(task)
def tell(**event): print(json.dumps(event, ensure_ascii=False), flush=True)
for event in does.get("events", []): tell(**event)
print(does.get("stderr", ""), file=sys.stderr)
if "error" in does: tell(type="error", message=does["error"]); sys.exit(1)
if not does.get("silent"): tell(type="thought", data="Hm.")
time.sleep(does.get("takes", 0))
text = does.get("text", {text!r})
tell(type="text", data=text[:9]); tell(type="text", data=text[9:] + "\\n")
tell(type="end", stopReason=does.get("stop", "end_turn"), sessionId="s-1", modelUsage={{does.get("model", "grok-4.7"): {{}}}},
     usage={{"input_tokens": 2400, "cache_read_input_tokens": 7000, "cache_creation_input_tokens": 1000, "output_tokens": 600, "reasoning_tokens": 500}})
'''


@pytest.fixture
def plan(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    program = folder / "grok"
    program.write_text(FAKE.format(python=sys.executable, text=TEXT))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("XAI_API_KEY", "x-key")
    (tmp_path / "person").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "person"))
    storage = current_storage()
    made = GrokPlan(storage.grok_plan_path, storage.grok_plan_home, PlanWait(finish=20, turn=10, poll=0.02, grace=1))
    made.sign_in()
    made.turn(True)
    return made


def _does(plan, **what):
    with open(os.path.join(plan.home, "does.json"), "w") as f:
        json.dump(what, f)


def _asked(plan):
    try:
        with open(os.path.join(plan.home, "asked.jsonl")) as f:
            return [json.loads(line) for line in f]
    except FileNotFoundError:
        return []


@pytest.fixture
def api(monkeypatch):
    """What the API key is asked, answered without a network."""
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from langchain_xai import ChatXAI

    asked = []

    def stream(self, messages, *args, **kwargs):
        asked.append(messages)
        yield ChatGenerationChunk(message=AIMessageChunk(content="From ", response_metadata={"model_name": MODEL}))
        yield ChatGenerationChunk(message=AIMessageChunk(content="the API.", usage_metadata={
            "input_tokens": 10, "output_tokens": 5, "total_tokens": 15}, response_metadata={"finish_reason": "stop"}))

    monkeypatch.setattr(ChatXAI, "_stream", stream)
    return asked


def _streamed(plan, messages, effort="medium", model=MODEL, tools=False):
    provider = XAIProvider(plan=lambda: plan)
    llm = provider.create(model, "x-key", effort=effort)
    reply = None
    for chunk in (provider.with_web_search(llm) if tools else llm).stream(messages):
        reply = chunk if reply is None else reply + chunk
    return reply


# ── What is asked, and how ───────────────────────────────────────────


def test_a_question_that_stands_alone_is_written_on_the_plan(plan, api):
    reply = _streamed(plan, [SystemMessage("Be brief."), HumanMessage("Review this")])
    assert reply.content == TEXT and api == []
    assert paid_by_plan(reply) == GROK_PLAN and plan_refusal(reply) is None
    # The program counts cached input apart; LangChain counts it in.
    assert reply.usage_metadata["input_tokens"] == 10400
    assert reply.usage_metadata["input_token_details"]["cache_read"] == 7000
    assert reply.usage_metadata["output_token_details"]["reasoning"] == 500
    [asked] = _asked(plan)
    assert asked["task"].endswith("Be brief.\n\nReview this" + TASK_END)
    assert not any("Review" in a for a in asked["args"])  # not on the command line


def test_the_program_gets_no_tools_and_none_of_our_keys(plan, api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    _streamed(plan, [HumanMessage("Why?")])
    [asked] = _asked(plan)
    args = asked["args"]
    # An empty --tools would leave every tool on, so it keeps one, taken away next.
    assert args[args.index("--tools") + 1] == "read_file"
    assert set(args[args.index("--disallowed-tools") + 1].split(",")) == {"read_file", "search_tool", "use_tool", "Agent"}
    assert {"--no-subagents", "--no-plan", "--disable-web-search"} <= set(args)
    assert not {"--yolo", "--always-approve", "--system-prompt-override"} & set(args)
    assert args[args.index("--model") + 1] == MODEL and args[args.index("--effort") + 1] == "medium"
    assert asked["env"]["HOME"] == plan.home != os.environ["HOME"]
    assert not [k for k in asked["env"] if "KEY" in k]
    assert not os.path.exists(asked["cwd"])  # removed afterwards, the request with it
    with open(os.path.join(plan.home, ".grok", "hooks", "no-tools.json")) as f:
        assert "deny" in json.load(f)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    with open(os.path.join(plan.home, ".grok", "config.toml"), "rb") as f:
        settings = tomllib.load(f)
    assert settings["features"]["telemetry"] == "off" and settings["telemetry"]["trace_upload"] is False
    assert not any(settings["compat"]["claude"].values())


def test_no_file_named_in_the_request_is_read_into_it(plan, api):
    said = "See @/etc/hosts, @ ~/.grok/auth.json, (@notes.md) and a@b.c"
    _does(plan, text="You wrote @\u2060/etc/hosts and a@b.c")
    reply = _streamed(plan, [HumanMessage(said)])
    [asked] = _asked(plan)
    # The program's rule: an "@" that doesn't follow a word starts a file name.
    assert not re.search(r"(?<![A-Za-z0-9_])@(?!\u2060)", asked["task"])
    assert said in asked["task"].replace("@\u2060", "@") and "a@b.c" in asked["task"]
    assert reply.content == "You wrote @/etc/hosts and a@b.c"


@pytest.mark.parametrize("messages, options", [
    ([HumanMessage("Why?"), AIMessage("Because."), HumanMessage("And?")], {}),
    ([HumanMessage("Why?")], {"tools": True}),
    ([HumanMessage("Why?")], {"effort": None}),
    ([HumanMessage("Why?")], {"effort": "high"}),  # the plan may write it at medium and not say so
    ([HumanMessage("Why?")], {"model": "grok-4.3"}),  # not on the plan
])
def test_anything_else_stays_on_the_api_key(plan, api, messages, options):
    reply = _streamed(plan, messages, **options)
    assert reply.content == "From the API." and len(api) == 1 and _asked(plan) == []
    assert not paid_by_plan(reply) and plan_refusal(reply) is None


def test_other_efforts_are_asked_once_someone_says_the_plan_has_them(plan, api):
    plan.ask_at(["high", "medium"])
    assert plan.status()["efforts"] == ["medium", "high"]
    assert paid_by_plan(_streamed(plan, [HumanMessage("Why?")], effort="high"))
    with pytest.raises(ValueError, match="hihg"):
        plan.ask_at(["hihg"])


# ── When it gives no answer ──────────────────────────────────────────


@pytest.mark.parametrize("does, said, state", [
    ({"error": "subscription:free-usage-exhausted for a@b.c"}, "usage limit", "paused"),
    ({"error": "personal-team-blocked:spending-limit: You ran out of credits"}, "usage limit", "paused"),
    ({"error": 'request failed: "http_status": 402'}, "usage limit", "paused"),
    ({"error": "Not signed in. To authenticate without a browser, run:"}, "sign-in has ended", "ended"),
    ({"error": "This account has been suspended"}, "suspended", "suspended"),
    ({"error": "stream closed"}, "gave no answer", "in use"),
    ({"stop": "max_tokens"}, "gave no answer", "in use"),
    ({"text": ""}, "gave no answer", "in use"),
    ({"text": "INCOMPLETE REQUEST."}, "cut the request short", "in use"),
    ({"stderr": "--effort/--reasoning-effort: model does not support reasoning effort; ignoring"}, "reasoning effort", "in use"),
    ({"model": "grok-4.5"}, "another model answered", "in use"),
    ({"events": [{"type": "auto_compact_completed"}]}, "summed the request up", "in use"),
])
def test_the_api_key_writes_it_instead_and_the_reply_says_why(plan, api, does, said, state):
    _does(plan, **does)
    reply = _streamed(plan, [HumanMessage("Why?")])
    assert reply.content == "From the API." and not paid_by_plan(reply)
    assert said in plan_refusal(reply) and "a@b.c" not in plan_refusal(reply)
    assert plan.status()["state"] == state
    _streamed(plan, [HumanMessage("Why?")])
    assert (len(_asked(plan)) == 2) is (state == "in use")


@pytest.mark.parametrize("silent, state", [(True, "paused"), (False, "in use")])
def test_only_an_answer_nothing_came_of_pauses_the_plan(plan, api, silent, state):
    _does(plan, takes=60, silent=silent)
    hurried = GrokPlan(plan.path, plan.home, PlanWait(finish=1.5, turn=1, poll=0.02, grace=0.1))
    assert "in time" in plan_refusal(_streamed(hurried, [HumanMessage("Why?")]))
    assert plan.status()["state"] == state


@pytest.mark.parametrize("effort, longest_answer", [("low", 60), ("medium", 1600), ("high", 1600)])
def test_the_wait_leaves_time_for_the_api_key(effort, longest_answer):
    from app.llm.effort import timeout_factor
    from app.services import debate

    wait = GrokPlan.WAIT.at(effort)
    needed = wait.finish + wait.grace + longest_answer
    assert needed < arena.BACKGROUND_ARENA_TIMEOUT_SECONDS
    assert needed < debate.MODEL_TIMEOUT_SECONDS * timeout_factor(effort)


def test_a_refused_tool_is_told_and_one_that_ran_spoils_the_answer(plan, api):
    call = {"type": "tool_call", "toolCallId": "c1", "toolName": "read_file", "status": "pending"}
    _does(plan, events=[call, {"type": "tool_call_update", "toolCallId": "c1", "status": "failed"}])
    reply = _streamed(plan, [HumanMessage("Why?")])
    assert reply.content == TEXT and "tried to use tools" in plan_remark(reply)
    _does(plan, events=[call, {"type": "tool_call_update", "toolCallId": "c1", "status": "completed"}])
    assert "used tools" in plan_refusal(_streamed(plan, [HumanMessage("Why?")]))


def test_a_separator_inside_a_line_loses_no_text(plan, api):
    _does(plan, text="Before the break\u2028after it\u0085and on.")
    assert _streamed(plan, [HumanMessage("Why?")]).content == "Before the break\u2028after it\u0085and on."


@pytest.mark.parametrize("does", [{}, {"error": "stream closed"}])
def test_the_program_keeps_no_copy_of_the_conversation(plan, api, does):
    _does(plan, **does)
    _streamed(plan, [HumanMessage("Why?")])
    assert not os.path.exists(os.path.join(plan.home, ".grok", "sessions"))


# ── Turning it on ────────────────────────────────────────────────────


def test_signing_in_alone_changes_nothing(plan):
    plan.turn(False)
    assert current_grok_plan() is None and plan.status()["state"] == "off"
    plan.turn(True)
    assert current_grok_plan().path == plan.path
    assert plan.status()["models"] == ["grok-4.7", "grok-4.5"]


def test_the_models_command_exiting_well_is_no_sign_in(plan):
    os.remove(os.path.join(plan.home, "signed-in"))
    assert plan.signed_in() is False
    with pytest.raises(PlanUnavailable, match="nobody is signed in"):
        plan.turn(True)


def test_the_commands(plan):
    from app.cli import app

    def run(*args):
        return CliRunner().invoke(app, ["grok", *args])

    shown = run("status", "--format", "json")
    assert shown.exit_code == 0 and json.loads(shown.stdout)["state"] == "in use"
    assert "Reasoning efforts: medium (" in run("status").stdout
    assert "Reasoning efforts: medium, high (" in run("on", "--effort", "medium", "--effort", "high").stdout
    assert run("on", "--effort", "hihg").exit_code == 1
    assert "still billed to the API key" in " ".join(run("off").stdout.split())
    assert "Not signed in" in run("logout").stdout
    assert run("on").exit_code == 1
    signed = run("login")
    assert signed.exit_code == 0 and "training" in signed.output and "Top-up" in signed.output


# ── Through a whole turn ─────────────────────────────────────────────


@pytest.mark.parametrize("limited", [False, True])
def test_a_turn_records_who_paid_and_tells_the_caller_when_it_was_the_api_key(plan, api, monkeypatch, limited):
    from app.services.context import ContextSettings
    from app.services.metrics import describe

    monkeypatch.setitem(PROVIDERS, "xai", XAIProvider(plan=lambda: plan))
    _does(plan, **({"error": "usage limit"} if limited else {}))

    async def turn():
        async with arena.open_graph() as graph:
            events = [e async for e in arena.run_arena(graph, "Why?", "thread-1", [MODEL],
                                                       context=ContextSettings(reasoning_effort="medium"))]
            return events, await spend.recorded_calls(graph)

    events, [call] = asyncio.run(turn())
    [answer] = [e for e in events if e["type"] == "end"]
    said = " ".join(answer["notices"])
    if limited:
        assert answer["content"] == "From the API." and answer["metrics"]["cost_usd"] > 0
        assert "the Grok plan's usage limit was reached" in said
    else:
        assert answer["content"] == TEXT and "billed" not in said
        assert answer["metrics"]["paid_by"] == GROK_PLAN and answer["metrics"]["cost_usd"] == 0
        assert call["on_plan"] and call["plan_value_usd"] > 0
        assert "Grok plan" in describe(answer["metrics"])
