"""Answers written on a person's subscription by its provider's own agent
program, run on this machine: Google's in llm/google_plan.py, xAI's in
llm/grok_plan.py.

- A ``ProgramPlan`` runs the unmodified program in a home folder of its own
  (``home``), so neither the settings nor the hooks of anyone's own sessions
  reach an answer, nor the other way round. It never looks at the program's
  sign-in. ``on`` in its record says whether answers use it: signing in alone
  changes nothing.
- ``plan_first`` makes a chat class ask it first: only for one whole task, a
  question that stands on its own with the files attached to it, asked at a
  chosen effort. A turn that continues a conversation, one with web search,
  and every helper call go to the API key. An answer is passed on only once it
  is complete, so whatever goes wrong before that, the API key can still be
  asked, and the reply says so (``plan_refusal``).

The text it reads is other people's, and it is an agent. Each program is given
no tools, an answer whose run used one all the same is thrown away, it starts
in an empty folder, and on macOS the system keeps it from the person's files
and keychain (``confined``). One answer is written at a time per plan on this
machine."""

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
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

from app.llm.effort import HARD_TIMEOUT_FACTOR
from app.llm.plans import PAID_BY, PLAN_NAMES, REFUSED, REMARK, PlanRecord, PlanUnavailable, file_lock

log = logging.getLogger(__name__)

PAUSE_AFTER_LIMIT = 1800.0

# The hook, as both programs take one, that refuses every tool.
REFUSE_TOOL = {"type": "command", "timeout": 10, "command": "echo '" + json.dumps(
    {"decision": "deny", "reason": "No tools are available: answer from the request."}) + "'"}

# An agent may otherwise put its answer in a file, which nobody would see.
TASK = ("Answer the request below completely in your reply. Everything you need is in it: "
        "there are no files to open, and no tools are available. It ends with the line END OF REQUEST; "
        "if that line is missing, part of it was lost: then reply only INCOMPLETE REQUEST.\n\n")
TASK_END = "\n\nEND OF REQUEST"
_INCOMPLETE = re.compile(r"\W*INCOMPLETE REQUEST\W*", re.I)

# What the child may see of this process's environment: never its API keys.
_PASSED_ON = ("USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TERM",
              "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy")

SANDBOX = "/usr/bin/sandbox-exec"
# The last rule that matches decides. Google's program keeps its sign-in in
# the keychain through `security`; in a home folder without one, macOS puts a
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


@dataclass(frozen=True)
class PlanAnswer:
    """One complete answer: its text, its token counts as LangChain gives a
    reply's, and the tools it asked for and was refused."""

    text: str
    usage: Optional[dict[str, Any]] = None
    tools_refused: tuple[str, ...] = ()


class ProgramPlan(PlanRecord):
    """A provider's program signed in under ``home``, and what is known about
    it. A subclass says how that program is run and read."""

    PROGRAM: str  # its command
    CALLED: str  # what a person calls the program
    PLAN: str  # a key of plans.PLAN_NAMES
    VENDOR: str
    ANSWERS: str  # whose answers it writes
    COMMAND: str  # the `crucible` command that signs in
    USAGE_PAGE: str  # where a person reads about its limits
    FINISHED = "stop"  # how the provider's API names a complete answer
    LARGEST_TASK: int  # bytes
    WAIT = PlanWait()
    # What it says when it gives no answer.
    SUSPENDED: re.Pattern
    LIMIT: re.Pattern
    SIGNED_OUT: re.Pattern

    def __init__(self, path: str, home: str, wait: Optional[PlanWait] = None,
                 environ: Mapping[str, str] = os.environ, clock: Callable[[], float] = time.time):
        super().__init__(path)
        self.home, self.wait = home, wait or self.WAIT
        self._environ, self._clock = environ, clock

    # ── What a program differs in ──

    def _sign_in(self) -> int:
        """Run its own sign-in, in this terminal and the browser: its exit code."""
        raise NotImplementedError

    def signed_in(self) -> bool:
        raise NotImplementedError

    def _listed_models(self) -> list[str]:
        """The models it offers; none when it doesn't say."""
        raise NotImplementedError

    def offers(self, model_id: str, effort: str) -> bool:
        """Whether to ask the plan for this model at this effort: also when
        its models couldn't be read, since its refusal is then reported."""
        raise NotImplementedError

    def remaining(self) -> list[dict[str, Any]]:
        """What is left of the plan's allowance, per window: [{window, left (0
        to 1), resets (epoch seconds, or None)}]. Empty when the program
        doesn't say."""
        return []

    def _lock_down(self) -> None:
        """Write the settings that keep it from acting, in its own home."""
        raise NotImplementedError

    def _asked(self, task: str, model_id: str, effort: str, seconds: float, folder: str) -> tuple[list[str], str]:
        """Its arguments for one task, started in ``folder``, and its stdin."""
        raise NotImplementedError

    def _read_answer(self, out: str, err: str, model_id: str) -> PlanAnswer:
        """The answer in its output. PlanUnavailable without a complete one."""
        raise NotImplementedError

    def _forget(self, out: str, folder: str) -> None:
        """Delete its own copy of a conversation started in ``folder``: the
        app keeps the one that is deleted with its thread."""
        raise NotImplementedError

    @property
    def name(self) -> str:
        return PLAN_NAMES[self.PLAN]

    @property
    def _suspended(self) -> str:
        return f"{self.VENDOR} has suspended this account's use of the {self.CALLED}"

    @property
    def _ended(self) -> str:
        return f"the {self.VENDOR} sign-in has ended ({self.COMMAND})"

    @property
    def _limit(self) -> str:
        return f"the {self.name}'s usage limit was reached"

    # ── The program ──

    def program(self) -> str:
        """Where the CLI is: found when signing in, since a server started by
        another program may not have it on its PATH."""
        found = self.read().get("program")
        if found and os.access(found, os.X_OK):
            return found
        found = shutil.which(self.PROGRAM, path=self._environ.get("PATH"))
        if not found:
            raise PlanUnavailable(f"{self.VENDOR}'s {self.CALLED} ({self.PROGRAM}) isn't installed here")
        return os.path.abspath(found)

    def _child_env(self) -> dict[str, str]:
        os.makedirs(self.home, mode=0o700, exist_ok=True)
        return {**{k: self._environ[k] for k in _PASSED_ON if k in self._environ},
                "HOME": self.home, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}

    def _run(self, *args: str, timeout: Optional[float] = 60, **options: Any) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(self._confined(self.program(), *args), env=self._child_env(), cwd=self.home, timeout=timeout,
                                  encoding="utf-8", **options)
        except subprocess.TimeoutExpired:
            raise PlanUnavailable(f"the {self.CALLED} didn't answer") from None

    def _confined(self, *command: str) -> list[str]:
        return confined(command, self.home, self._environ.get("HOME"))

    # ── The sign-in ──

    def sign_in(self) -> None:
        program = self.program()
        if self._sign_in() or not self.signed_in():
            raise PlanUnavailable(f"the {self.VENDOR} sign-in wasn't completed")
        with self.change() as record:
            record["program"] = program
            for gone in ("ended", "paused_until", "paused_for", "suspended"):
                record.pop(gone, None)
        self.read_models()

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
        models = self._listed_models()
        if not models:
            log.warning("Could not read the models of the %s", self.name)
            return
        with self.change() as record:
            record["models"] = models

    @property
    def in_use(self) -> bool:
        return bool(self.read().get("on"))

    def turn(self, on: bool) -> None:
        """Let answers use the plan, or not."""
        if on:
            if not self.signed_in():
                raise PlanUnavailable(f"nobody is signed in to {self.VENDOR} here")
            self.read_models()
        with self.change() as record:
            if on and record.get("suspended"):
                raise PlanUnavailable(self._suspended)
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

    def answer(self, task: str, model_id: str, effort: str) -> PlanAnswer:
        """One task's answer. PlanUnavailable when there is no complete answer."""
        started, wait = time.monotonic(), self.wait.at(effort)
        task = TASK + task + TASK_END
        if len(task.encode()) > self.LARGEST_TASK:
            raise PlanUnavailable(f"the request is longer than the {self.name}'s program takes")
        self._usable()
        with self._my_turn(started, wait):
            self._usable()  # the answer before it may have met the limit
            self._check_allowance()
            left = wait.finish - (time.monotonic() - started)
            return self._write(task, model_id, effort, left, fair=left > wait.finish * 0.8)

    def _usable(self) -> None:
        record = self.read()
        if record.get("suspended"):
            raise PlanUnavailable(self._suspended)
        if record.get("ended"):
            raise PlanUnavailable(self._ended)
        if record.get("paused_until", 0) > self._clock():
            raise PlanUnavailable(record.get("paused_for") or self._limit)

    def _check_allowance(self) -> None:
        # With nothing left the program doesn't refuse, it waits.
        spent = [w for w in self.remaining() if w["left"] <= 0]
        if spent:
            until = max(w["resets"] or self._clock() + PAUSE_AFTER_LIMIT for w in spent)
            raise self._paused(self._limit, until)

    @contextmanager
    def _my_turn(self, started: float, wait: PlanWait) -> Iterator[None]:
        while True:
            try:
                lock = file_lock(self.path + ".writing", wait=False)
                lock.__enter__()
                break
            except BlockingIOError:
                if time.monotonic() - started > wait.turn:
                    raise PlanUnavailable(f"the {self.name} was busy with other answers") from None
                time.sleep(wait.poll)
        try:
            yield
        finally:
            lock.__exit__(None, None, None)

    def _write(self, task: str, model_id: str, effort: str, seconds: float, fair: bool) -> PlanAnswer:
        self._lock_down()
        with tempfile.TemporaryDirectory(prefix="crucible-task-") as folder:
            args, request = self._asked(task, model_id, effort, seconds, folder)
            command = self._confined(self.program(), *args)
            try:
                child = subprocess.Popen(command, cwd=folder, env=self._child_env(), encoding="utf-8", start_new_session=True,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as error:  # it updates itself, and may be half written
                raise PlanUnavailable(f"the {self.CALLED} couldn't be started ({type(error).__name__})") from None
            out = ""
            try:
                out, err = child.communicate(request, timeout=seconds + self.wait.grace)
            except subprocess.TimeoutExpired as late:
                out = late.output or b""
                out = out if isinstance(out, str) else out.decode(errors="replace")
                raise self._too_slow(fair and self._held_up(out)) from None
            finally:
                _end(child)  # before its copy goes, or it could write it again
                self._forget(out, folder)
        try:
            answer = self._read_answer(out, err, model_id)
        except TimeoutError:
            raise self._too_slow(fair) from None
        if _INCOMPLETE.fullmatch(answer.text):
            raise PlanUnavailable(f"the {self.name}'s program cut the request short")
        return answer

    def _used_tools(self, model_id: str, used: Sequence[str]) -> PlanUnavailable:
        log.error("%s used tools though every one is refused: %s", model_id, used)
        return PlanUnavailable(f"the {self.name}'s program used tools it isn't given")

    def _held_up(self, out: str) -> bool:
        """Whether a run ended for taking too long may have been waiting for
        something, its quota or its provider, not writing a long answer."""
        return True

    def _too_slow(self, pause: bool) -> PlanUnavailable:
        # What held it up would hold up the next answers too, so they don't
        # try; unless this one spent its time waiting its turn.
        reason = f"the {self.name} gave no answer in time"
        return self._paused(reason) if pause else PlanUnavailable(reason)

    def _paused(self, reason: str, until: Optional[float] = None) -> PlanUnavailable:
        self._note(paused_until=until or self._clock() + PAUSE_AFTER_LIMIT, paused_for=reason)
        return PlanUnavailable(reason)

    def _refused(self, said: str) -> PlanUnavailable:
        # What it said may name the account, and the reason is stored with
        # the reply: only the log gets it.
        log.warning("The %s gave no answer: %s", self.CALLED, said.strip()[-2000:])
        if self.SUSPENDED.search(said):
            self._note(suspended=True, on=False)
            log.error("%s: %s answers are billed to the API key, and the plan won't be asked again. Appeal with %s, "
                      "then sign in again.", self._suspended, self.ANSWERS, self.VENDOR)
            return PlanUnavailable(f"{self._suspended}, so the plan was turned off")
        if self.LIMIT.search(said):
            return self._paused(self._limit)
        if self.SIGNED_OUT.search(said) and self._sign_in_ended(said):
            self._note(ended=True)
            log.error("The %s sign-in has ended: %s answers are billed to the API key until someone runs `%s`.",
                      self.VENDOR, self.ANSWERS, self.COMMAND)
            return PlanUnavailable(self._ended)
        return PlanUnavailable(f"the {self.CALLED} gave no answer")

    def _sign_in_ended(self, said: str) -> bool:
        """Whether words about signing in mean that nobody is signed in."""
        return not self._still_signed_in()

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


def events(out: str) -> Iterator[dict[str, Any]]:
    """The program's output, one JSON object a line."""
    for line in out.split("\n"):  # not splitlines: an answer may hold U+2028, unescaped
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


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


def plan_first(made: type) -> type:
    """``made`` (a chat class) with its streamed answers asked of ``plan``
    first: ``plan_model`` at ``plan_effort``."""
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    class PlanFirstChat(made):
        plan: Any = None
        plan_model: str = ""
        plan_effort: str = ""

        def _stream(self, messages, *args, **kwargs):
            plan, model = self.plan, self.plan_model
            task = None if kwargs.get("tools") else whole_task(messages)
            if task is None or not plan.offers(model, self.plan_effort):
                yield from super()._stream(messages, *args, **kwargs)
                return
            try:
                answer = plan.answer(task, model, self.plan_effort)
            except PlanUnavailable as reason:
                refused = str(reason)
            else:
                note = {PAID_BY: plan.PLAN}
                if answer.tools_refused:
                    note[REMARK] = f"tried to use tools, which it isn't given on the {plan.name}: it answered without them."
                yield ChatGenerationChunk(message=AIMessageChunk(
                    content=answer.text, usage_metadata=answer.usage,
                    response_metadata={"model_name": model, "finish_reason": plan.FINISHED, "metadata": note}))
                return
            log.warning("%s was asked at the API key: %s", model, refused)
            noted = False
            for chunk in super()._stream(messages, *args, **kwargs):
                if not noted:  # once: chunks' metadata is joined, text to text
                    chunk.message.response_metadata = {**chunk.message.response_metadata, "metadata": {REFUSED: refused}}
                    noted = True
                yield chunk

    return PlanFirstChat
