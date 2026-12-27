"""Gemini answers written on the person's own Google AI plan, by Google's
Antigravity CLI (``agy``).

Google lets other programs run its unmodified CLI in headless mode and call
it as a subagent; it forbids using the sign-in anywhere else, and turning the
CLI into a plain model endpoint (https://antigravity.google/terms, section 6).
So this module only ever runs the program, never looks at its sign-in, leaves
its own instructions in place, and hands it one whole task at a time: a
question that stands on its own, with the files attached to it. A turn that
continues a conversation, one with web search, and every helper call go to
the API key.

- ``GooglePlan`` runs the program in a home folder of its own (``home``), so
  neither the settings nor the hooks of anyone's own Antigravity sessions
  reach an answer, nor the other way round. ``on`` in its record says whether
  answers use it: signing in alone changes nothing.
- ``plan_first`` makes a Gemini chat class ask it first. Its answer is passed
  on only once it is complete, so whatever goes wrong before that, the API
  key can still be asked, and the reply says so (``plan_refusal``).

The text it reads is other people's, and it is an agent: every tool is denied
(``LOCKED``), it starts in an empty folder, and on macOS the system keeps it
from the person's files and keychain (``confined``). One answer is written at a time
on this machine."""

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

from app.core.storage import current_storage, has_storage
from app.llm.effort import HARD_TIMEOUT_FACTOR
from app.llm.plans import GOOGLE_PLAN, PAID_BY, REFUSED, REMARK, PlanRecord, PlanUnavailable, file_lock

log = logging.getLogger(__name__)

PROGRAM = "agy"
USAGE_HELP = "https://antigravity.google/docs/plans"

PAUSE_AFTER_LIMIT = 1800.0

# `strict` asks before every tool, and headless there is nobody to ask, so
# each is refused; the rules refuse them whatever the mode. AI credits, which
# cost money once the plan's quota is used up, stay off.
LOCKED = {
    "agentMode": "",
    "toolPermission": "strict",
    "allowNonWorkspaceAccess": False,
    "useG1Credits": False,
    "permissions": {"deny": [f"{action}(*)" for action in (
        "command", "read_file", "write_file", "read_url", "execute_url", "download_url", "mcp")]},
}

# Permissions know nothing of some tools (web search and subagents ran despite
# the rules above), so a hook in the program's own home refuses every one.
NO_TOOLS = {"no-tools": {"PreToolUse": [{"matcher": "*", "hooks": [{
    "type": "command", "timeout": 10,
    "command": "echo '" + json.dumps({"decision": "deny", "reason": "No tools are available: answer from the request."}) + "'",
}]}]}}

# An agent may otherwise put its answer in a file, which nobody would see.
TASK = ("Answer the request below completely in your reply. Everything you need is in it: "
        "there are no files to open, and no tools are available. It ends with the line END OF REQUEST; "
        "if that line is missing, part of it was lost: then reply only INCOMPLETE REQUEST.\n\n")
TASK_END = "\n\nEND OF REQUEST"
_INCOMPLETE = re.compile(r"\W*INCOMPLETE REQUEST\W*", re.I)
# The program cuts a message at about 191,000 bytes and only marks the place
# (found by trying, 1.6.4), so a review would judge files it saw part of.
LARGEST_TASK = 180_000

# What the child may see of this process's environment: never its API keys.
_PASSED_ON = ("USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TERM",
              "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy")

SANDBOX = "/usr/bin/sandbox-exec"
# The last rule that matches decides. The program keeps its sign-in in the
# keychain through `security`; in a home folder without one, macOS puts a
# "Keychain Not Found" dialog on the screen each time it saves a renewed
# sign-in. Kept from it, the program uses a file in its own home.
CONFINED = """(version 1)
(allow default)
(deny process-exec (literal "/usr/bin/security"))
(deny file-read-data file-write* (subpath (param "PERSON")))
(allow file-read-data file-write* (subpath (param "HOME")))
(allow file-read-data (literal (param "PROGRAM")) (literal (param "LINK")))
"""


def confined(command: Sequence[str], home: str, person: Optional[str], sandbox: str = SANDBOX) -> list[str]:
    """``command`` kept from the keychain and from everything in the
    ``person``'s home folder but ``home`` and the program itself. Unchanged
    where the system has no sandbox-exec (it is macOS's)."""
    if not person or not os.access(sandbox, os.X_OK):
        return list(command)
    paths = {"PERSON": os.path.realpath(person), "HOME": os.path.realpath(home),
             "PROGRAM": os.path.realpath(command[0]), "LINK": command[0]}
    return [sandbox, *(part for name, path in paths.items() for part in ("-D", f"{name}={path}")), "-p", CONFINED, *command]


_SUSPENDED = re.compile(r"violation of (the )?terms of service|service has been disabled|account[^.\n]{0,20} suspended", re.I)
_SIGNED_OUT = re.compile(r"authentication|not signed in|sign in", re.I)
_LIMIT = re.compile(r"quota|resource.?exhausted|rate.?limit|usage limit|\b429\b", re.I)


@dataclass(frozen=True)
class PlanWait:
    """How long the plan may take, in seconds, before the API key is asked.
    ``finish`` counts from the request, waiting for its turn included. With
    the longest answers at the API key (about 20 minutes at high effort) it
    must fit in the time a background turn and a debate round get
    (arena.BACKGROUND_ARENA_TIMEOUT_SECONDS, debate.MODEL_TIMEOUT_SECONDS):
    a run ended by its own limit loses an answer already being paid for."""

    finish: float = 22 * 60
    turn: float = 10 * 60  # waiting for the answer before it
    poll: float = 1.0
    grace: float = 20.0  # for the program to end by itself once `finish` is over

    def at(self, effort: str) -> "PlanWait":
        """At an effort level: below medium a debate round gets a third of the
        time (effort.timeout_factor), so the plan does too."""
        if effort not in ("minimal", "low"):
            return self
        return replace(self, finish=self.finish / HARD_TIMEOUT_FACTOR, turn=self.turn / HARD_TIMEOUT_FACTOR)


DEFAULT_WAIT = PlanWait()


class GooglePlan(PlanRecord):
    """The Antigravity CLI signed in under ``home``, and what is known about it."""

    def __init__(self, path: str, home: str, wait: PlanWait = DEFAULT_WAIT,
                 environ: Mapping[str, str] = os.environ, clock: Callable[[], float] = time.time):
        super().__init__(path)
        self.home, self.wait = home, wait
        self._environ, self._clock = environ, clock

    # ── The program ──

    def program(self) -> str:
        """Where the CLI is: found when signing in, since a server started by
        another program may not have it on its PATH."""
        found = self.read().get("program")
        if found and os.access(found, os.X_OK):
            return found
        found = shutil.which(PROGRAM, path=self._environ.get("PATH"))
        if not found:
            raise PlanUnavailable("Google's Antigravity CLI (agy) isn't installed here")
        return os.path.abspath(found)

    def _child_env(self) -> dict[str, str]:
        os.makedirs(self.home, mode=0o700, exist_ok=True)
        return {**{k: self._environ[k] for k in _PASSED_ON if k in self._environ},
                "HOME": self.home, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}

    def _run(self, *args: str, timeout: Optional[float] = 60, **options: Any) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(self._confined(self.program(), *args), env=self._child_env(), cwd=self.home, timeout=timeout,
                                  text=True, **options)
        except subprocess.TimeoutExpired:
            raise PlanUnavailable("the Antigravity CLI didn't answer") from None

    def _confined(self, *command: str) -> list[str]:
        return confined(command, self.home, self._environ.get("HOME"))

    # ── The sign-in ──

    def sign_in(self) -> None:
        """Google's own sign-in, in this terminal and the browser."""
        program = self.program()
        if self._run("login", timeout=None).returncode or not self.signed_in():
            raise PlanUnavailable("the Google sign-in wasn't completed")
        with self.change() as record:
            record["program"] = program
            for gone in ("ended", "paused_until", "paused_for", "suspended"):
                record.pop(gone, None)
        self.read_models()

    def signed_in(self) -> bool:
        return self._run("login", "--status", capture_output=True).returncode == 0

    def _still_signed_in(self) -> bool:
        try:
            return self.signed_in()
        except PlanUnavailable:  # the program is gone
            return False

    def sign_out(self) -> None:
        self._run("logout", capture_output=True)
        with self.change() as record:
            record.clear()

    def read_models(self) -> None:
        """Ask what the plan offers and store it. A failure keeps the last list."""
        listed = self._run("models", capture_output=True)
        models = re.findall(r"^\s*([a-z][a-z0-9.]*(?:-[a-z0-9.]+)+)\s", listed.stdout, re.M)
        if listed.returncode or not models:
            log.warning("Could not read the Google AI plan's models")
            return
        with self.change() as record:
            record["models"] = models

    def remaining(self) -> list[dict[str, Any]]:
        """What is left of the plan's allowance for Gemini, per window:
        [{window: "5h" | "weekly", left (0 to 1), resets (epoch seconds, or
        None)}]. Empty when the program doesn't say."""
        try:
            told = json.loads(self._run("usage", "--json", capture_output=True).stdout)
            buckets = [b for g in told["command"]["data"]["groups"] for b in g["buckets"] if b["id"].startswith("gemini")]
            return [{"window": b["window"], "left": float(b["remaining_fraction"]),
                     "resets": datetime.fromisoformat(b["reset_time"]).timestamp() if b.get("reset_time") else None}
                    for b in buckets]
        except (PlanUnavailable, ValueError, KeyError, TypeError, AttributeError):
            return []

    @property
    def in_use(self) -> bool:
        return bool(self.read().get("on"))

    def turn(self, on: bool) -> None:
        """Let answers use the plan, or not."""
        if on:
            if not self.signed_in():
                raise PlanUnavailable("nobody is signed in to Google here")
            self.read_models()
        with self.change() as record:
            if on and record.get("suspended"):
                raise PlanUnavailable("Google has suspended this account's use of Antigravity")
            record["on"] = on

    def status(self) -> dict[str, Any]:
        """{state: signed out | ended | suspended | off | paused | in use, models (None: unknown), remaining}."""
        record = self.read()
        if record.get("suspended"):
            state = "suspended"
        elif record.get("ended"):
            state = "ended"
        elif not record.get("program") or not self._still_signed_in():
            state = "ended" if record.get("on") else "signed out"
        elif not record.get("on"):
            state = "off"
        else:
            state = "paused" if record.get("paused_until", 0) > self._clock() else "in use"
        known = state in ("off", "paused", "in use")
        return {"state": state, "models": record.get("models"), "remaining": self.remaining() if known else []}

    # ── An answer ──

    def offers(self, model_id: str, effort: str) -> bool:
        """Whether to ask the plan for this model at this effort: also when
        its models couldn't be read, since its refusal is then reported."""
        models = self.read().get("models")
        return models is None or slug(model_id, effort) in models

    def answer(self, task: str, model_id: str, effort: str) -> dict[str, Any]:
        """The program's own result for one task: {response, usage, …}.
        PlanUnavailable when there is no complete answer."""
        started, wait = time.monotonic(), self.wait.at(effort)
        task = TASK + task + TASK_END
        if len(task.encode()) > LARGEST_TASK:
            raise PlanUnavailable("the request is longer than the Google AI plan's program takes")
        self._usable()
        with self._my_turn(started, wait):
            self._usable()  # the answer before it may have met the limit
            self._check_allowance()
            left = wait.finish - (time.monotonic() - started)
            return self._write(task, slug(model_id, effort), left, fair=left > wait.finish * 0.8)

    def _usable(self) -> None:
        record = self.read()
        if record.get("suspended"):
            raise PlanUnavailable("Google has suspended this account's use of Antigravity")
        if record.get("ended"):
            raise PlanUnavailable("the Google sign-in has ended (crucible antigravity login)")
        if record.get("paused_until", 0) > self._clock():
            raise PlanUnavailable(record.get("paused_for") or "the Google AI plan's usage limit was reached")

    def _check_allowance(self) -> None:
        # With nothing left the program doesn't refuse, it waits.
        spent = [w for w in self.remaining() if w["left"] <= 0]
        if spent:
            until = max(w["resets"] or self._clock() + PAUSE_AFTER_LIMIT for w in spent)
            raise self._paused("the Google AI plan's usage limit was reached", until)

    @contextmanager
    def _my_turn(self, started: float, wait: PlanWait) -> Iterator[None]:
        while True:
            try:
                lock = file_lock(self.path + ".writing", wait=False)
                lock.__enter__()
                break
            except BlockingIOError:
                if time.monotonic() - started > wait.turn:
                    raise PlanUnavailable("the Google AI plan was busy with other answers") from None
                time.sleep(wait.poll)
        try:
            yield
        finally:
            lock.__exit__(None, None, None)

    def _refuse_tools(self) -> None:
        path = os.path.join(self.home, ".gemini", "config", "hooks.json")
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(NO_TOOLS, f, indent=1)

    def _write(self, task: str, model: str, seconds: float, fair: bool) -> dict[str, Any]:
        self._refuse_tools()
        # On stdin, where neither the length nor `ps` matters.
        request = json.dumps({"event": "user", "message": {"content": task}}) + "\n"
        command = self._confined(
            self.program(), "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands",
            "--model", model, "--settings", json.dumps(LOCKED), "--print-timeout", f"{max(1, int(seconds))}s")
        with tempfile.TemporaryDirectory(prefix="crucible-task-") as empty:
            try:
                child = subprocess.Popen(command, cwd=empty, env=self._child_env(), text=True, start_new_session=True,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as error:  # it updates itself, and may be half written
                raise PlanUnavailable(f"the Antigravity CLI couldn't be started ({type(error).__name__})") from None
            try:
                out, err = child.communicate(request, timeout=seconds + self.wait.grace)
            except subprocess.TimeoutExpired as late:
                _end(child)  # or it could write its copy again
                self._forget(late.output or "")
                raise self._too_slow(fair) from None
            finally:
                _end(child)
        self._forget(out)
        result = _result(out)
        if result.get("finished_reason") == "print_timeout":
            raise self._too_slow(fair)
        if result.get("status") != "SUCCESS" or not (result.get("response") or "").strip():
            raise self._refused(f"{result.get('error') or ''}\n{err}")
        if _INCOMPLETE.fullmatch(result["response"]):
            raise PlanUnavailable("the Google AI plan's program cut the request short")
        tools = _tools(out)
        if used := [name for name, state in tools if state == "DONE"]:
            log.error("%s used tools though every one is refused: %s", model, used)
            raise PlanUnavailable("the Google AI plan's program used tools it isn't given")
        return {**result, "tools_refused": [name for name, _ in tools]}

    def _too_slow(self, fair: bool) -> PlanUnavailable:
        # With the quota used up the program waits for it to come back, so
        # the next answers don't try either; unless this one spent its time
        # waiting its turn.
        reason = "the Google AI plan gave no answer in time"
        return self._paused(reason) if fair else PlanUnavailable(reason)

    def _forget(self, out: str | bytes) -> None:
        """Delete the program's own copy of the conversation: the app keeps
        the one that is deleted with its thread."""
        found = re.search(r'"conversation_id": ?"([\w-]+)"', out if isinstance(out, str) else out.decode(errors="replace"))
        if not found:
            return
        try:
            done = self._run("conversations", "clean", "--yes", found[1], capture_output=True)
        except PlanUnavailable:
            done = None
        # Its transcript, with the whole request in it, survives that.
        transcript = os.path.join(self.home, ".gemini", "antigravity-cli", "brain", found[1])
        shutil.rmtree(transcript, ignore_errors=True)
        if done is None or done.returncode or os.path.exists(transcript):
            log.warning("The Antigravity CLI kept its copy of a conversation, in %s", self.home)

    def _paused(self, reason: str, until: Optional[float] = None) -> PlanUnavailable:
        self._note(paused_until=until or self._clock() + PAUSE_AFTER_LIMIT, paused_for=reason)
        return PlanUnavailable(reason)

    def _refused(self, said: str) -> PlanUnavailable:
        # What it said may name the account, and the reason is stored with
        # the reply: only the log gets it.
        log.warning("The Antigravity CLI gave no answer: %s", said.strip()[-2000:])
        if _SUSPENDED.search(said):
            self._note(suspended=True, on=False)
            log.error("Google has suspended this account's use of Antigravity: Gemini answers are billed to the API "
                      "key, and the plan won't be asked again. Appeal with Google, then sign in again.")
            return PlanUnavailable("Google has suspended this account's use of Antigravity, so the plan was turned off")
        if _LIMIT.search(said):
            return self._paused("the Google AI plan's usage limit was reached")
        if _SIGNED_OUT.search(said) and not self.signed_in():  # "authentication timed out" may be the network
            self._note(ended=True)
            log.error("The Google sign-in has ended: Gemini answers are billed to the API key until someone runs "
                      "`crucible antigravity login`.")
            return PlanUnavailable("the Google sign-in has ended (crucible antigravity login)")
        return PlanUnavailable("the Antigravity CLI gave no answer")

    def _note(self, **facts: Any) -> None:
        with self.change() as record:
            record.update(facts)


def _end(child: subprocess.Popen) -> None:
    """End the program and whatever it started: left running, it would go on
    using the plan."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # all of it has ended
    child.wait()
    for pipe in (child.stdin, child.stdout, child.stderr):
        if pipe:
            pipe.close()


def _events(out: str) -> Iterator[dict[str, Any]]:
    """The program's output, one JSON object a line."""
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _tools(out: str) -> list[tuple[str, str]]:
    """The tools a run asked for, and how each ended: (name, state)."""
    steps = (event.get("step_update") or {} for event in _events(out))
    return [(s.get("tool_name") or "?", s["state"]) for s in steps
            if s.get("step_type") in ("tool", "subagent") and s.get("state") not in (None, "ACTIVE")]


def _result(out: str) -> dict[str, Any]:
    results = [event.get("result") or {} for event in _events(out) if event.get("event") == "result"]
    return results[-1] if results else {}


def slug(model_id: str, effort: str) -> str:
    """Antigravity's name for a model at an effort level."""
    return f"{model_id.removeprefix('models/')}-{effort}"


def whole_task(messages: Sequence[Any]) -> Optional[str]:
    """The request as one task, or None when it isn't one: an earlier answer
    in it (a conversation going on), or anything but text."""
    parts = []
    for message in messages:
        if message.type not in ("system", "human"):
            return None
        blocks = [message.content] if isinstance(message.content, str) else message.content
        for block in blocks:
            text = block if isinstance(block, str) else block.get("text") if block.get("type") == "text" else None
            if text is None:
                return None
            parts.append(text)
    return "\n\n".join(p for p in parts if p.strip()) or None


def current_google_plan() -> Optional[GooglePlan]:
    """This run's storage's plan; None unless it is turned on."""
    if not has_storage():
        return None
    storage = current_storage()
    plan = GooglePlan(storage.google_plan_path, storage.google_plan_home)
    return plan if plan.in_use else None


def plan_first(made: type) -> type:
    """``made`` (a Gemini chat class) with its streamed answers asked of
    ``plan`` first, at ``plan_effort``."""
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    class PlanFirstGemini(made):
        plan: Any = None
        plan_effort: str = ""

        def _stream(self, messages, *args, **kwargs):
            task = None if kwargs.get("tools") else whole_task(messages)
            if task is None or not self.plan.offers(self.model, self.plan_effort):
                yield from super()._stream(messages, *args, **kwargs)
                return
            try:
                result = self.plan.answer(task, self.model, self.plan_effort)
            except PlanUnavailable as reason:
                refused = str(reason)
            else:
                note = {PAID_BY: GOOGLE_PLAN}
                if result["tools_refused"]:
                    note[REMARK] = "tried to use tools, which it isn't given on the Google AI plan: it answered without them."
                yield ChatGenerationChunk(message=AIMessageChunk(
                    content=result["response"].strip("\n"), usage_metadata=_usage(result.get("usage") or {}),
                    response_metadata={"model_name": self.model.removeprefix("models/"), "finish_reason": "STOP",
                                       "metadata": note}))
                return
            log.warning("%s was asked at the API key: %s", self.model, refused)
            noted = False
            for chunk in super()._stream(messages, *args, **kwargs):
                if not noted:  # once: chunks' metadata is joined, text to text
                    chunk.message.response_metadata = {**chunk.message.response_metadata, "metadata": {REFUSED: refused}}
                    noted = True
                yield chunk

    return PlanFirstGemini


def _usage(usage: Mapping[str, Any]) -> Any:
    """Its token counts as LangChain gives a reply's. The input includes
    Antigravity's own instructions."""
    read, written = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    if not read and not written:
        return None
    return {"input_tokens": read, "output_tokens": written, "total_tokens": read + written,
            "input_token_details": {"cache_read": int(usage.get("cache_read_tokens") or 0)},
            "output_token_details": {"reasoning": int(usage.get("thinking_tokens") or 0)}}
