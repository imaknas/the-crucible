"""What the subscriptions that can pay for an answer have in common.

A plan is asked first and the provider's API key when the plan gives no
answer, which the reply records: who paid (``PAID_BY``) or why the plan
didn't (``REFUSED``), and anything else to know about it (``REMARK``); the turn
reports the last two. OpenAI's is
llm/chatgpt_plan.py, Google's llm/google_plan.py, xAI's llm/grok_plan.py."""

import json
import os
import tempfile
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Optional

PAID_BY = "crucible_paid_by"
REFUSED = "crucible_plan_refused"
REMARK = "crucible_plan_remark"

CHATGPT_PLAN = "chatgpt_plan"
GOOGLE_PLAN = "google_plan"
GROK_PLAN = "grok_plan"
PLAN_NAMES = {CHATGPT_PLAN: "ChatGPT plan", GOOGLE_PLAN: "Google AI plan", GROK_PLAN: "Grok plan"}


class PlanUnavailable(Exception):
    """The plan can't write this answer; the message says why, to a person."""


def paid_by_plan(message: Any) -> Optional[str]:
    """The plan (a key of ``PLAN_NAMES``) that paid for a reply, if one did."""
    name = _note(message).get(PAID_BY)
    return name if name in PLAN_NAMES else None


def plan_refusal(message: Any) -> Optional[str]:
    """Why a reply was billed to the API key though a plan is in use."""
    return _note(message).get(REFUSED)


def plan_remark(message: Any) -> Optional[str]:
    """What to know about a reply a plan wrote, following the model's name."""
    return _note(message).get(REMARK)


def _note(message: Any) -> Mapping[str, Any]:
    # LangChain keeps a response's own `metadata` on the message.
    note = (getattr(message, "response_metadata", None) or {}).get("metadata")
    return note if isinstance(note, dict) else {}


@contextmanager
def file_lock(path: str, wait: bool = True) -> Iterator[None]:
    """Hold ``path``'s lock against every other process. BlockingIOError when
    it is taken and ``wait`` is off."""
    import fcntl  # not on Windows, where the app runs without a plan

    with open(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield


class PlanRecord:
    """What is known about a plan, stored at ``path`` (mode 600). Several
    processes share it (the web server, the CLI, an MCP server per agent
    session), so every use reads the file again and changes are made under a
    lock."""

    def __init__(self, path: str):
        self.path = path

    def read(self) -> dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    @contextmanager
    def change(self) -> Iterator[dict[str, Any]]:
        """The stored record, to change in place: written back whole (mode
        600, replaced in one step) while no other process can. Also when the
        block raises, so tokens that were just renewed are never lost."""
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        with file_lock(self.path + ".lock"):
            record = self.read()
            before = json.dumps(record, sort_keys=True)
            try:
                yield record
            finally:
                if json.dumps(record, sort_keys=True) != before:
                    prefix = "." + os.path.basename(self.path).removesuffix(".json") + "-"
                    fd, name = tempfile.mkstemp(dir=folder, prefix=prefix)  # mkstemp's mode is 600
                    with open(fd, "w", encoding="utf-8") as f:
                        json.dump(record, f, indent=1)
                    os.replace(name, self.path)
