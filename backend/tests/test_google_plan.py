"""Gemini answers on the person's Google AI plan (llm/google_plan.py), against
a stand-in for Google's CLI: an executable that keeps what it was given and
answers in the documented stream-json form."""

import asyncio
import json
import os
import stat
import subprocess
import sys
import threading
import time

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from typer.testing import CliRunner

from app.core.storage import current_storage
from app.llm.google_plan import GooglePlan, current_google_plan
from app.llm.plans import GOOGLE_PLAN, PlanUnavailable, paid_by_plan, plan_refusal, plan_remark
from app.llm.program_plan import SANDBOX, TASK_END, PlanWait, whole_task
from app.llm.providers import PROVIDERS, GoogleProvider
from app.services import arena, spend

MODEL = "gemini-4-carbon"
TEXT = "Two problems: the lock, and the clock."
SUSPENDED = "This service has been disabled in this account for violation of Terms of Service. Please submit an appeal."

FAKE = '''#!{python}
import json, os, sys, time
home = os.environ["HOME"]
def there(name): return os.path.exists(os.path.join(home, name))
does = json.load(open(os.path.join(home, "does.json"))) if there("does.json") else {{}}
args = sys.argv[1:]
if args[:1] == ["login"]:
    if "--status" not in args and not does.get("login_fails"): open(os.path.join(home, "signed-in"), "w").close()
    sys.exit(0 if there("signed-in") else 1)
if args == ["logout"]: os.remove(os.path.join(home, "signed-in")); sys.exit(0)
if args[:2] == ["conversations", "clean"]:
    open(os.path.join(home, "forgotten"), "a").write(args[-1] + "\\n"); sys.exit(0)
if args == ["usage", "--json"]:
    if "left" not in does: sys.exit(1)
    print(json.dumps({{"command": {{"data": {{"groups": [
        {{"name": "Gemini", "buckets": [{{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.5, "reset_time": "2099-01-03T17:00:00Z"}},
                                       {{"id": "gemini-5h", "window": "5h", "remaining_fraction": does["left"], "reset_time": "2099-01-01T22:00:00Z"}}]}},
        {{"name": "Claude", "buckets": [{{"id": "3p-5h", "window": "5h", "remaining_fraction": 0}}]}}]}}}}}}))
    sys.exit(0)
if args == ["models"]:
    print("Fetching available models...")
    for m in does.get("models", ["gemini-4-carbon-high", "gemini-4-neon-high", "claude-opus-5-5-high"]): print(m.ljust(30) + "A Name (High)")
    sys.exit(0)
asked = json.loads(sys.stdin.readline())
with open(os.path.join(home, "asked.jsonl"), "a") as f:
    f.write(json.dumps({{"args": args, "env": dict(os.environ), "cwd": os.getcwd(), "files": os.listdir("."),
                        "task": asked["message"]["content"], "at": time.time()}}) + "\\n")
print(json.dumps({{"event": "init", "conversation_id": "c-1", "init": {{"tools": ["run_command"]}}}}), flush=True)
if does.get("starts"):
    import subprocess
    child = subprocess.Popen(["/bin/sleep", "60"]); open(os.path.join(home, "child"), "w").write(str(child.pid))
log = os.path.join(home, ".gemini", "antigravity-cli", "brain", "c-1"); os.makedirs(log, exist_ok=True)
with open(os.path.join(log, "transcript.jsonl"), "w") as f: f.write(asked["message"]["content"])
with open(os.path.join(home, ".gemini", "config", "hooks.json")) as f: open(os.path.join(home, "hooks-seen"), "w").write(f.read())
for state in does.get("tool", []):
    print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "tool", "tool_name": "search_web", "state": state}}}}))
if "reads" in does:
    import subprocess
    kept = []
    for attempt in (lambda: open(does["reads"]).read(), lambda: open(does["reads"], "w"), lambda: subprocess.run(["/usr/bin/security", "help"])):
        try: attempt(); kept.append("allowed")
        except PermissionError: kept.append("refused")
    does["result"] = {{"response": " ".join(kept)}}
time.sleep(does.get("takes", 0))
result = {{"status": "SUCCESS", "response": {text!r} + "\\n", "num_turns": 1,
          "usage": {{"input_tokens": 10400, "output_tokens": 600, "thinking_tokens": 500, "cache_read_tokens": 8000}}}}
result.update(does.get("result", {{}}))
print(does.get("stderr", ""), file=sys.stderr)
print(json.dumps({{"event": "result", "result": result}}))
sys.exit(0 if result["status"] == "SUCCESS" else 1)
'''


@pytest.fixture
def plan(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    program = folder / "agy"
    program.write_text(FAKE.format(python=sys.executable, text=TEXT))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
    (tmp_path / "person").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "person"))
    storage = current_storage()
    made = GooglePlan(storage.google_plan_path, storage.google_plan_home, PlanWait(finish=20, turn=10, poll=0.02, grace=1))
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
    from langchain_google_genai import ChatGoogleGenerativeAI

    asked = []

    def stream(self, messages, *args, **kwargs):
        asked.append(messages)
        yield ChatGenerationChunk(message=AIMessageChunk(content="From ", response_metadata={"model_name": MODEL}))
        yield ChatGenerationChunk(message=AIMessageChunk(content="the API.", usage_metadata={
            "input_tokens": 10, "output_tokens": 5, "total_tokens": 15}, response_metadata={"finish_reason": "STOP"}))

    monkeypatch.setattr(ChatGoogleGenerativeAI, "_stream", stream)
    return asked


def _streamed(plan, messages, effort="high", model=MODEL, tools=False):
    provider = GoogleProvider(plan=lambda: plan)
    llm = provider.create(model, "g-key", effort=effort)
    reply = None
    for chunk in (provider.with_web_search(llm) if tools else llm).stream(messages):
        reply = chunk if reply is None else reply + chunk
    return reply


# ── What is asked, and how ───────────────────────────────────────────


def test_a_question_that_stands_alone_is_written_on_the_plan(plan, api):
    reply = _streamed(plan, [SystemMessage("Be brief."), HumanMessage("/review @~/.ssh this")])
    assert reply.content == TEXT and api == []
    assert paid_by_plan(reply) == GOOGLE_PLAN and plan_refusal(reply) is None
    assert reply.usage_metadata["input_tokens"] == 10400
    assert reply.usage_metadata["output_token_details"]["reasoning"] == 500
    [asked] = _asked(plan)
    assert asked["task"].endswith("Be brief.\n\n/review @~/.ssh this" + TASK_END)
    assert not any("review" in a for a in asked["args"])  # not on the command line


def test_the_program_gets_no_tools_no_credits_and_none_of_our_keys(plan, api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    _streamed(plan, [HumanMessage("Why?")])
    [asked] = _asked(plan)
    args = asked["args"]
    assert args[args.index("--model") + 1] == "gemini-4-carbon-high"
    assert "--disable-slash-commands" in args and "--dangerously-skip-permissions" not in args
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["toolPermission"] == "strict" and settings["agentMode"] == "" and settings["useG1Credits"] is False
    assert {"command(*)", "read_file(*)", "write_file(*)", "mcp(*)"} <= set(settings["permissions"]["deny"])
    assert asked["env"]["HOME"] == plan.home != os.environ["HOME"]
    assert not [k for k in asked["env"] if "KEY" in k]
    assert asked["files"] == [] and not os.path.exists(asked["cwd"])  # an empty folder, removed afterwards


@pytest.mark.parametrize("messages, options", [
    ([HumanMessage("Why?"), AIMessage("Because."), HumanMessage("And?")], {}),
    ([HumanMessage([{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}])], {}),
    ([HumanMessage("Why?")], {"tools": True}),
    ([HumanMessage("Why?")], {"effort": None}),
    ([HumanMessage("Why?")], {"model": "gemini-4-argon"}),  # not on the plan
])
def test_anything_else_stays_on_the_api_key(plan, api, messages, options):
    reply = _streamed(plan, messages, **options)
    assert reply.content == "From the API." and len(api) == 1 and _asked(plan) == []
    assert not paid_by_plan(reply) and plan_refusal(reply) is None


def test_a_call_that_does_not_stream_is_not_asked_of_the_plan(plan, monkeypatch):
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_google_genai import ChatGoogleGenerativeAI

    monkeypatch.setattr(ChatGoogleGenerativeAI, "_generate",
                        lambda self, *a, **k: ChatResult(generations=[ChatGeneration(message=AIMessage("Helper."))]))
    llm = GoogleProvider(plan=lambda: plan).create(MODEL, "g-key", effort="high")
    assert llm.invoke("Summarize").content == "Helper." and _asked(plan) == []


def test_whole_task_joins_text_and_refuses_the_rest():
    assert whole_task([SystemMessage("A"), HumanMessage([{"type": "text", "text": "B"}, "C"])]) == "A\n\nB\n\nC"
    assert whole_task([]) is None and whole_task([AIMessage("A")]) is None


# ── When it gives no answer ──────────────────────────────────────────


@pytest.mark.parametrize("does, said, again", [
    ({"result": {"status": "ERROR", "response": "", "error": "RESOURCE_EXHAUSTED: quota used up for a@b.c"}}, "usage limit", False),
    ({"result": {"status": "ERROR", "response": "", "error": SUSPENDED}}, "suspended", False),
    ({"result": {"finished_reason": "print_timeout", "response": "Half an ans"}}, "in time", False),
    ({"result": {"response": ""}}, "gave no answer", True),
    ({"result": {"status": "ERROR", "error": "stream closed"}}, "gave no answer", True),
    ({"result": {"status": "ERROR", "error": "authentication failed or timed out"}}, "gave no answer", True),  # still signed in
])
def test_the_api_key_writes_it_instead_and_the_reply_says_why(plan, api, does, said, again):
    _does(plan, **does)
    reply = _streamed(plan, [HumanMessage("Why?")])
    assert reply.content == "From the API." and not paid_by_plan(reply)
    assert said in plan_refusal(reply) and "a@b.c" not in plan_refusal(reply)
    _streamed(plan, [HumanMessage("Why?")])
    assert (len(_asked(plan)) == 2) is again


@pytest.mark.skipif(not os.path.exists(SANDBOX), reason="sandbox-exec is macOS's")
def test_the_program_is_kept_from_the_persons_files_and_keychain(plan, api, tmp_path):
    secret = tmp_path / "person" / "secret.txt"
    secret.write_text("mine")
    _does(plan, reads=str(secret))
    assert _streamed(plan, [HumanMessage("Why?")]).content == "refused refused refused"
    assert secret.read_text() == "mine"


def test_every_tool_is_refused_by_a_hook_and_one_that_ran_spoils_the_answer(plan, api):
    _does(plan, tool=["ACTIVE", "ERROR"])
    reply = _streamed(plan, [HumanMessage("Why?")])
    assert reply.content == TEXT and "tried to use tools" in plan_remark(reply)
    with open(os.path.join(plan.home, "hooks-seen")) as f:
        [gate] = json.load(f)["no-tools"]["PreToolUse"]
    [hook] = gate["hooks"]
    said = subprocess.run(hook["command"], shell=True, capture_output=True, text=True).stdout
    assert gate["matcher"] == "*" and json.loads(said)["decision"] == "deny"
    _does(plan, tool=["ACTIVE", "DONE"])
    assert "used tools" in plan_refusal(_streamed(plan, [HumanMessage("Why?")]))


def test_a_request_the_program_would_cut_goes_to_the_api_key(plan, api):
    assert "longer than" in plan_refusal(_streamed(plan, [HumanMessage("字" * (GooglePlan.LARGEST_TASK // 3))]))
    assert _asked(plan) == []
    _does(plan, result={"response": "INCOMPLETE REQUEST.\n"})
    assert "cut the request short" in plan_refusal(_streamed(plan, [HumanMessage("Why?")]))


def test_a_used_up_allowance_is_seen_before_asking_and_waits_for_its_reset(plan, api):
    _does(plan, left=0.25)
    assert paid_by_plan(_streamed(plan, [HumanMessage("Why?")]))
    assert [(w["window"], w["left"]) for w in plan.status()["remaining"]] == [("weekly", 0.5), ("5h", 0.25)]
    _does(plan, left=0)
    for _ in range(2):
        assert "usage limit" in plan_refusal(_streamed(plan, [HumanMessage("Why?")]))
    assert len(_asked(plan)) == 1 and plan.read()["paused_until"] > time.time() + 10 * 365 * 86400


def test_a_suspension_turns_the_plan_off_until_someone_signs_in_again(plan, api):
    _does(plan, result={"status": "ERROR", "response": "", "error": SUSPENDED})
    _streamed(plan, [HumanMessage("Why?")])
    assert plan.status()["state"] == "suspended" and current_google_plan() is None
    with pytest.raises(PlanUnavailable, match="suspended"):
        plan.turn(True)
    plan.sign_in()
    assert plan.status()["state"] == "off"


def test_an_ended_sign_in_is_not_tried_again(plan, api):
    os.remove(os.path.join(plan.home, "signed-in"))
    _does(plan, result={"status": "ERROR", "response": "", "error": "authentication required"})
    assert "sign-in has ended" in plan_refusal(_streamed(plan, [HumanMessage("Why?")]))
    _streamed(plan, [HumanMessage("Why?")])
    assert len(_asked(plan)) == 1 and plan.status()["state"] == "ended"


def test_a_pause_ends(plan, api):
    _does(plan, result={"status": "ERROR", "response": "", "error": "quota"})
    _streamed(plan, [HumanMessage("Why?")])
    assert plan.status()["state"] == "paused"
    _does(plan)
    later = GooglePlan(plan.path, plan.home, plan.wait, clock=lambda: time.time() + 3600)
    assert paid_by_plan(_streamed(later, [HumanMessage("Why?")]))


def test_a_program_that_never_ends_is_ended_with_all_it_started(plan, api):
    _does(plan, takes=60, starts=True)
    hurried = GooglePlan(plan.path, plan.home, PlanWait(finish=1.5, turn=1, poll=0.02, grace=0.1))
    started = time.monotonic()
    assert "in time" in plan_refusal(_streamed(hurried, [HumanMessage("Why?")]))
    assert time.monotonic() - started < 10
    with open(os.path.join(plan.home, "child")) as f:
        child = f.read()
    for _ in range(50):
        state = subprocess.run(["ps", "-o", "stat=", "-p", child], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            break
        time.sleep(0.05)
    else:
        pytest.fail("the program's child is still running")


def test_one_answer_is_written_at_a_time(plan, api):
    _does(plan, takes=0.6)
    replies = []
    threads = [threading.Thread(target=lambda: replies.append(_streamed(plan, [HumanMessage("Why?")]))) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    first, second = sorted(a["at"] for a in _asked(plan))
    assert second - first >= 0.6 and all(paid_by_plan(r) for r in replies)


def test_answers_waiting_their_turn_do_not_ask_again_after_a_suspension(plan, api):
    _does(plan, takes=0.5, result={"status": "ERROR", "response": "", "error": SUSPENDED})
    replies = []
    threads = [threading.Thread(target=lambda: replies.append(_streamed(plan, [HumanMessage("Why?")]))) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(_asked(plan)) == 1 and all("suspended" in plan_refusal(r) for r in replies)


def test_an_answer_that_waited_too_long_for_its_turn_goes_to_the_api_key(plan, api):
    from app.llm.plans import file_lock

    impatient = GooglePlan(plan.path, plan.home, PlanWait(finish=5, turn=0.1, poll=0.02, grace=1))
    with file_lock(plan.path + ".writing"):
        assert "busy" in plan_refusal(_streamed(impatient, [HumanMessage("Why?")]))
    assert _asked(plan) == []


@pytest.mark.parametrize("effort, longest_answer", [("low", 7 * 60), ("medium", 20 * 60), ("high", 20 * 60)])
def test_the_wait_leaves_time_for_the_api_key(effort, longest_answer):
    from app.llm.effort import timeout_factor
    from app.services import debate

    wait = GooglePlan.WAIT.at(effort)
    needed = wait.finish + wait.grace + longest_answer
    assert needed < arena.BACKGROUND_ARENA_TIMEOUT_SECONDS
    assert needed < debate.MODEL_TIMEOUT_SECONDS * timeout_factor(effort)


@pytest.mark.parametrize("takes, waited, state", [(60, False, "paused"), (60, True, "in use")])
def test_only_an_answer_that_had_its_time_pauses_the_plan(plan, api, takes, waited, state):
    from app.llm.plans import file_lock

    _does(plan, takes=takes)
    hurried = GooglePlan(plan.path, plan.home, PlanWait(finish=2, turn=1.8, poll=0.02, grace=0.1))
    busy = file_lock(plan.path + ".writing")
    if waited:
        busy.__enter__()
        threading.Timer(0.8, busy.__exit__, (None, None, None)).start()
    assert "in time" in plan_refusal(_streamed(hurried, [HumanMessage("Why?")]))
    assert plan.status()["state"] == state


def test_the_program_keeps_no_copy_of_the_conversation(plan, api):
    def forgotten():
        with open(os.path.join(plan.home, "forgotten")) as f:
            return f.read().split()

    _streamed(plan, [HumanMessage("Why?")])
    assert forgotten() == ["c-1"]
    assert os.listdir(os.path.join(plan.home, ".gemini", "antigravity-cli", "brain")) == []
    _does(plan, takes=60)
    _streamed(GooglePlan(plan.path, plan.home, PlanWait(finish=1, turn=1, poll=0.02, grace=0.1)), [HumanMessage("Why?")])
    assert forgotten() == ["c-1", "c-1"]


# ── Turning it on ────────────────────────────────────────────────────


def test_signing_in_alone_changes_nothing(plan):
    plan.turn(False)
    assert current_google_plan() is None and plan.status()["state"] == "off"
    plan.turn(True)
    assert current_google_plan().path == plan.path
    assert stat.S_IMODE(os.stat(plan.path).st_mode) == 0o600


def test_without_the_program_or_a_sign_in_it_cannot_be_turned_on(tmp_path):
    nowhere = GooglePlan(str(tmp_path / "p.json"), str(tmp_path / "home"), environ={"PATH": str(tmp_path)})
    with pytest.raises(PlanUnavailable, match="isn't installed"):
        nowhere.turn(True)
    assert nowhere.status()["state"] == "signed out"


def test_the_commands(plan):
    from app.cli import app

    def run(*args):
        return CliRunner().invoke(app, ["antigravity", *args])

    shown = run("status", "--format", "json")
    assert shown.exit_code == 0 and '"in use"' in shown.stdout and "gemini-4-carbon-high" in shown.stdout
    assert "claude" not in run("status").stdout
    assert "still billed to the API key" in run("off").stdout.replace("\n", " ")
    assert "Not signed in" in run("logout").stdout
    refused = run("on")
    assert refused.exit_code == 1
    assert run("login").exit_code == 0


# ── Through a whole turn ─────────────────────────────────────────────


@pytest.mark.parametrize("limited", [False, True])
def test_a_turn_records_who_paid_and_tells_the_caller_when_it_was_the_api_key(plan, api, monkeypatch, limited):
    from app.services.context import ContextSettings
    from app.services.metrics import describe

    monkeypatch.setitem(PROVIDERS, "google", GoogleProvider(plan=lambda: plan))
    if limited:
        _does(plan, result={"status": "ERROR", "response": "", "error": "quota"})
    else:
        _does(plan, tool=["ACTIVE", "ERROR"])

    async def turn():
        async with arena.open_graph() as graph:
            events = [e async for e in arena.run_arena(graph, "Why?", "thread-1", [MODEL],
                                                       context=ContextSettings(reasoning_effort="high"))]
            return events, await spend.recorded_calls(graph)

    events, [call] = asyncio.run(turn())
    [answer] = [e for e in events if e["type"] == "end"]
    said = " ".join(answer["notices"])
    if limited:
        assert answer["content"] == "From the API." and answer["metrics"]["cost_usd"] > 0
        assert "was billed to the Google API key: the Google AI plan's usage limit was reached" in said
    else:
        assert answer["content"] == TEXT and "billed" not in said
        assert "tried to use tools" in said
        assert answer["metrics"]["paid_by"] == GOOGLE_PLAN and answer["metrics"]["cost_usd"] == 0
        assert call["on_plan"] and call["plan_value_usd"] > 0
        assert "Google AI plan" in describe(answer["metrics"])
