"""Grok answers written on the person's own X subscription, by xAI's Grok
Build CLI (``grok``): a ``ProgramPlan`` (llm/program_plan.py).

xAI documents its CLI's headless mode "for scripts, bots, or other
machine-friendly tasks", signed in or with an API key
(https://docs.grok.com/build/cli/headless-scripting), while its acceptable use
policy forbids "unauthorized" automated access. So this module only ever runs
the unmodified program that way, never looks at its sign-in, leaves its own
instructions in place, and hands it one whole task at a time.

What the program does was tried with 1.0.116 against a local server."""

import json
import logging
import os
import re
import shutil
from typing import Any, Mapping, Optional, Sequence

from app.core.storage import current_storage, has_storage
from app.llm.effort import LEVEL_ORDER
from app.llm.plans import GROK_PLAN, PlanUnavailable
from app.llm.program_plan import REFUSE_TOOL, PlanAnswer, PlanWait, ProgramPlan, events

log = logging.getLogger(__name__)

# The Plus plan writes at medium effort whatever is asked
# (https://docs.grok.com/build/agents-window/models-and-pricing), and nothing
# says so in its answer, which would be recorded at the effort asked for. So
# other levels are asked of the plan only once a person says theirs has them.
DEFAULT_EFFORTS = ("medium",)

# No tool is left: `--tools` keeps one and `--disallowed-tools` takes it away
# with the two that `--tools` always keeps. An empty `--tools`, or one naming
# a tool it doesn't know, leaves every tool on.
NO_TOOLS = ("--tools", "read_file", "--disallowed-tools", "read_file,search_tool,use_tool,Agent",
            "--no-subagents", "--no-plan", "--disable-web-search")

# If a later version names its tools otherwise, this still refuses each one.
NO_TOOLS_HOOK = {"hooks": {"PreToolUse": [{"hooks": [REFUSE_TOOL]}]}}

# Nothing but the answer: no reports to xAI, no second model call that sums
# the answer up, and nothing picked up from other agents' settings.
SETTINGS = """[cli]
auto_update = false
[features]
telemetry = "off"
feedback = false
session_recap = false
turn_summary = false
title_refresh = false
[telemetry]
trace_upload = false
[memory]
enabled = false
[workflows]
enabled = false
""" + "".join(f"[compat.{agent}]\n" + "".join(f"{what} = false\n" for what in kinds) for agent, kinds in (
    ("claude", ("agents", "hooks", "mcps", "rules", "skills")),
    ("cursor", ("agents", "hooks", "mcps", "rules", "skills")),
    ("codex", ("hooks", "skills"))))

# The program puts the content of any file named after an "@" into the
# request, `--verbatim` or not and past spaces, and the text is other
# people's: "@/etc/hosts", or its own sign-in. With a word joiner, which
# nobody sees, after the "@" no such file exists.
_MENTION = re.compile(r"(?<![A-Za-z0-9_])@")
_UNSEEN = "\u2060"


class GrokPlan(ProgramPlan):
    PROGRAM, CALLED, PLAN, VENDOR, ANSWERS = "grok", "Grok Build CLI", GROK_PLAN, "xAI", "Grok"
    COMMAND = "crucible grok login"
    USAGE_PAGE = "https://grok.com/dashboard"
    # About half the 256,000 tokens the Plus plan gives: past its window the
    # program sums a request up instead of refusing it.
    LARGEST_TASK = 400_000
    # Of 129 recorded Grok 4.7 answers a tenth took over 19 minutes, the
    # longest 28. This ends the plan's slowest, and leaves the API key time
    # for all but the very longest.
    WAIT = PlanWait(finish=17 * 60, turn=8 * 60)
    SUSPENDED = re.compile(r"account[^.\n]{0,30}\b(suspended|banned|disabled|terminated)", re.I)
    LIMIT = re.compile(r"out of credits|spending.limit|usage.limit|usage.exhausted|rate.?limit|too many requests|quota"
                       r"|payment required|\b(402|429)\b", re.I)
    SIGNED_OUT = re.compile(r"not signed in|session expired|authentication required|re-authenticate|\bunauthorized\b", re.I)

    def _sign_in(self) -> int:
        self._child_env()  # makes its home
        self._lock_down()
        return self._run("login", timeout=None).returncode

    def signed_in(self) -> bool:
        # It exits 0 either way, and tells only that a sign-in is stored.
        return "You are logged in with" in self._run("models", capture_output=True).stdout

    def _sign_in_ended(self, said: str) -> bool:
        return True  # it has already tried to renew it

    def _listed_models(self) -> list[str]:
        return re.findall(r"^\s+[*-] (\S+)", self._run("models", capture_output=True).stdout, re.M)

    @property
    def efforts(self) -> Sequence[str]:
        return self.read().get("efforts") or DEFAULT_EFFORTS

    def ask_at(self, efforts: Sequence[str]) -> None:
        """Set the effort levels the plan is asked for."""
        if unknown := [e for e in efforts if e not in LEVEL_ORDER]:
            raise ValueError(f"unknown reasoning effort: {', '.join(unknown)}")
        self._note(efforts=[e for e in LEVEL_ORDER if e in efforts])

    def offers(self, model_id: str, effort: str) -> bool:
        models = self.read().get("models")
        return effort in self.efforts and (models is None or model_id in models)

    def status(self) -> dict[str, Any]:
        return {**super().status(), "efforts": list(self.efforts)}

    def _lock_down(self) -> None:
        folder = os.path.join(self.home, ".grok")
        os.makedirs(os.path.join(folder, "hooks"), mode=0o700, exist_ok=True)
        with open(os.path.join(folder, "config.toml"), "w", encoding="utf-8") as f:
            f.write(SETTINGS)
        with open(os.path.join(folder, "hooks", "no-tools.json"), "w", encoding="utf-8") as f:
            json.dump(NO_TOOLS_HOOK, f, indent=1)

    def _asked(self, task: str, model_id: str, effort: str, seconds: float, folder: str) -> tuple[list[str], str]:
        # In a file, where neither the length nor `ps` matters: it doesn't read stdin.
        path = os.path.join(folder, "request.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(_MENTION.sub("@" + _UNSEEN, task))
        return ["--prompt-file", path, "--verbatim", "--output-format", "streaming-json", "--model", model_id,
                "--effort", effort, *NO_TOOLS, "--max-turns", "4", "--no-auto-update"], ""

    def _read_answer(self, out: str, err: str, model_id: str) -> PlanAnswer:
        told = list(events(out))
        text = "".join(e.get("data") or "" for e in told if e.get("type") == "text").replace("@" + _UNSEEN, "@")
        end = next((e for e in reversed(told) if e.get("type") == "end"), {})
        if end.get("stopReason") != "end_turn" or not text.strip():
            raise self._refused("\n".join([*(str(e.get("message")) for e in told if e.get("type") == "error"), err]))
        if re.search(r"effort.*\bignoring\b|\bignoring\b.*effort", err, re.I):
            raise PlanUnavailable(f"the {self.name} doesn't take this reasoning effort")
        if any(e.get("type") == "auto_compact_completed" for e in told):
            raise PlanUnavailable(f"the {self.name}'s program summed the request up")
        served = list(end.get("modelUsage") or {})
        if any(not name.startswith(model_id) for name in served):
            log.error("%s was answered by %s on the %s", model_id, served, self.name)
            raise PlanUnavailable(f"another model answered on the {self.name}")
        asked, ran = _tools(told)
        if ran:
            raise self._used_tools(model_id, ran)
        return PlanAnswer(text.strip("\n"), _usage(end.get("usage") or {}), tuple(asked))

    def _held_up(self, out: str) -> bool:
        # A used-up allowance is refused in seconds, but a server that fails
        # is asked again until the time is over, with nothing to show.
        return not any(e.get("type") in ("text", "thought") for e in events(out))

    def _forget(self, out: str, folder: str) -> None:
        # All of them, since only this app's answers are in this home, one at a
        # time: `grok sessions delete` leaves the prompt history, and a search
        # index beside the sessions holds the requests too.
        kept = os.path.join(self.home, ".grok", "sessions")
        shutil.rmtree(kept, ignore_errors=True)
        if os.path.exists(kept):
            log.warning("The Grok Build CLI kept its copy of a conversation, in %s", kept)


def _tools(told: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    """The tools a run asked for, and those of them that ran."""
    names = {e.get("toolCallId"): e.get("toolName") or "?" for e in told if e.get("type") == "tool_call"}
    ran = {e.get("toolCallId") for e in told
           if e.get("type") in ("tool_call", "tool_call_update") and e.get("status") in ("in_progress", "completed")}
    return list(names.values()), [names.get(call, "?") for call in ran]


def current_grok_plan() -> Optional[GrokPlan]:
    """This run's storage's plan; None unless it is turned on."""
    if not has_storage():
        return None
    storage = current_storage()
    plan = GrokPlan(storage.grok_plan_path, storage.grok_plan_home)
    return plan if plan.in_use else None


def _usage(usage: Mapping[str, Any]) -> Any:
    """Its token counts as LangChain gives a reply's: the program counts
    cached input apart. The input includes Grok Build's own instructions."""
    cached = int(usage.get("cache_read_input_tokens") or 0)
    read = int(usage.get("input_tokens") or 0) + cached + int(usage.get("cache_creation_input_tokens") or 0)
    written = int(usage.get("output_tokens") or 0)
    if not read and not written:
        return None
    return {"input_tokens": read, "output_tokens": written, "total_tokens": read + written,
            "input_token_details": {"cache_read": cached},
            "output_token_details": {"reasoning": int(usage.get("reasoning_tokens") or 0)}}
