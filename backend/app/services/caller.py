"""Who is calling: the project a CLI or MCP process runs for, so what each
model call cost can be told apart by project (services/spend.py).

The entry point resolves it once from its environment and sets it for the
process, like its Storage (core/storage.py); runs record it with each call
(chat.stream_turn stamps the run, metrics.call_entry each helper call).
None when the process doesn't say: never guessed.
"""

from contextvars import ContextVar, Token
from pathlib import PurePath
from typing import Mapping, Optional

# The web UI's own server: its turns are the person's, whatever folder the
# server was started from.
WEB_UI = "web UI"

_current: ContextVar[Optional[str]] = ContextVar("crucible_caller", default=None)


def caller_from_env(env: Mapping[str, str]) -> Optional[str]:
    """The calling project as the environment names it: brunna's
    ``BRUNNA_CALLER`` (set for the MCP servers it starts), else the folder
    name of Claude Code's ``CLAUDE_PROJECT_DIR`` (a worktree's
    ``<project>/.claude/worktrees/<name>`` counts as its project), else None."""
    if name := (env.get("BRUNNA_CALLER") or "").strip():
        return name
    folder = (env.get("CLAUDE_PROJECT_DIR") or "").strip()
    if not folder:
        return None
    parts = PurePath(folder).parts
    for i in range(len(parts) - 2):
        if parts[i] == ".claude" and parts[i + 1] == "worktrees" and i > 0:
            return parts[i - 1]
    return parts[-1] if parts else None


def current_caller() -> Optional[str]:
    return _current.get()


def set_caller(caller: Optional[str]) -> Token:
    return _current.set(caller)


def reset_caller(token: Token) -> None:
    _current.reset(token)
