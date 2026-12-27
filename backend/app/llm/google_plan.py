"""Gemini answers written on the person's own Google AI plan, by Google's
Antigravity CLI (``agy``): a ``ProgramPlan`` (llm/program_plan.py).

Google lets other programs run its unmodified CLI in headless mode and call
it as a subagent; it forbids using the sign-in anywhere else, and turning the
CLI into a plain model endpoint (https://antigravity.google/terms, section 6).
So this module only ever runs the program, never looks at its sign-in, leaves
its own instructions in place, and hands it one whole task at a time."""

import json
import logging
import os
import re
import shutil
from datetime import datetime
from typing import Any, Mapping, Optional

from app.core.storage import current_storage, has_storage
from app.llm.plans import GOOGLE_PLAN, PlanUnavailable
from app.llm.program_plan import REFUSE_TOOL, PlanAnswer, ProgramPlan, events

log = logging.getLogger(__name__)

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
NO_TOOLS = {"no-tools": {"PreToolUse": [{"matcher": "*", "hooks": [REFUSE_TOOL]}]}}


class GooglePlan(ProgramPlan):
    PROGRAM, CALLED, PLAN, VENDOR, ANSWERS = "agy", "Antigravity CLI", GOOGLE_PLAN, "Google", "Gemini"
    COMMAND, FINISHED = "crucible antigravity login", "STOP"
    USAGE_PAGE = "https://antigravity.google/docs/plans"
    # The program cuts a message at about 191,000 bytes and only marks the
    # place (found by trying, 1.6.4), so a review would judge files it saw
    # part of.
    LARGEST_TASK = 180_000
    SUSPENDED = re.compile(r"violation of (the )?terms of service|service has been disabled|account[^.\n]{0,20} suspended", re.I)
    LIMIT = re.compile(r"quota|resource.?exhausted|rate.?limit|usage limit|\b429\b", re.I)
    SIGNED_OUT = re.compile(r"authentication|not signed in|sign in", re.I)  # "authentication timed out" may be the network

    def _sign_in(self) -> int:
        return self._run("login", timeout=None).returncode

    def signed_in(self) -> bool:
        return self._run("login", "--status", capture_output=True).returncode == 0

    def _listed_models(self) -> list[str]:
        listed = self._run("models", capture_output=True)
        return [] if listed.returncode else re.findall(r"^\s*([a-z][a-z0-9.]*(?:-[a-z0-9.]+)+)\s", listed.stdout, re.M)

    def offers(self, model_id: str, effort: str) -> bool:
        models = self.read().get("models")
        return models is None or slug(model_id, effort) in models

    def remaining(self) -> list[dict[str, Any]]:
        try:
            told = json.loads(self._run("usage", "--json", capture_output=True).stdout)
            buckets = [b for g in told["command"]["data"]["groups"] for b in g["buckets"] if b["id"].startswith("gemini")]
            return [{"window": b["window"], "left": float(b["remaining_fraction"]),
                     "resets": datetime.fromisoformat(b["reset_time"]).timestamp() if b.get("reset_time") else None}
                    for b in buckets]
        except (PlanUnavailable, ValueError, KeyError, TypeError, AttributeError):
            return []

    def _lock_down(self) -> None:
        path = os.path.join(self.home, ".gemini", "config", "hooks.json")
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(NO_TOOLS, f, indent=1)

    def _asked(self, task: str, model_id: str, effort: str, seconds: float, folder: str) -> tuple[list[str], str]:
        # On stdin, where neither the length nor `ps` matters.
        request = json.dumps({"event": "user", "message": {"content": task}}) + "\n"
        return ["--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands",
                "--model", slug(model_id, effort), "--settings", json.dumps(LOCKED),
                "--print-timeout", f"{max(1, int(seconds))}s"], request

    def _read_answer(self, out: str, err: str, model_id: str) -> PlanAnswer:
        result = _result(out)
        if result.get("finished_reason") == "print_timeout":
            raise TimeoutError
        if result.get("status") != "SUCCESS" or not (result.get("response") or "").strip():
            raise self._refused(f"{result.get('error') or ''}\n{err}")
        tools = _tools(out)
        if used := [name for name, state in tools if state == "DONE"]:
            raise self._used_tools(model_id, used)
        return PlanAnswer(result["response"].strip("\n"), _usage(result.get("usage") or {}), tuple(name for name, _ in tools))

    def _forget(self, out: str, folder: str) -> None:
        found = re.search(r'"conversation_id": ?"([\w-]+)"', out)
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


def _tools(out: str) -> list[tuple[str, str]]:
    """The tools a run asked for, and how each ended: (name, state)."""
    steps = (event.get("step_update") or {} for event in events(out))
    return [(s.get("tool_name") or "?", s["state"]) for s in steps
            if s.get("step_type") in ("tool", "subagent") and s.get("state") not in (None, "ACTIVE")]


def _result(out: str) -> dict[str, Any]:
    results = [event.get("result") or {} for event in events(out) if event.get("event") == "result"]
    return results[-1] if results else {}


def slug(model_id: str, effort: str) -> str:
    """Antigravity's name for a model at an effort level."""
    return f"{model_id.removeprefix('models/')}-{effort}"


def current_google_plan() -> Optional[GooglePlan]:
    """This run's storage's plan; None unless it is turned on."""
    if not has_storage():
        return None
    storage = current_storage()
    plan = GooglePlan(storage.google_plan_path, storage.google_plan_home)
    return plan if plan.in_use else None


def _usage(usage: Mapping[str, Any]) -> Any:
    """Its token counts as LangChain gives a reply's. The input includes
    Antigravity's own instructions."""
    read, written = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    if not read and not written:
        return None
    return {"input_tokens": read, "output_tokens": written, "total_tokens": read + written,
            "input_token_details": {"cache_read": int(usage.get("cache_read_tokens") or 0)},
            "output_token_details": {"reasoning": int(usage.get("thinking_tokens") or 0)}}
