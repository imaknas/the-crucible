"""Who is calling: the project a CLI or MCP process runs for, so what each
model call cost can be told apart by project (services/spend.py).

The entry point resolves it once from its environment and sets it for the
process, like its Storage (core/storage.py); runs record it with each call
(chat.stream_turn stamps the run, metrics.call_entry each stored call),
with where it came from. None when nothing says: never guessed, and never
taken from a tool's arguments (a model could write anything there).
"""

from contextvars import ContextVar, Token
from typing import Any, Dict, Mapping, Optional, Tuple

# Where a caller came from, most trustworthy first.
PLATFORM = "platform"  # brunna's BRUNNA_CALLER, set by the platform that starts the process
CONFIGURED = "configured"  # CRUCIBLE_CALLER, written by whoever set the server up in their client
WEB = "web"  # the web UI's own server: its turns are the person's

# The web UI's caller, whatever folder its server was started from.
WEB_UI = "web UI"

# The coding agent's session a call came from, as brunna names it: with each
# MCP tools/call (one server outlives a session's /clear, which changes the
# id), or in the environment of a CLI run.
SESSION_META = "brunna/caller-session"
SESSION_ENV = "BRUNNA_CALLER_SESSION"
MAX_SESSION_CHARS = 200

_session: ContextVar[Optional[str]] = ContextVar("crucible_caller_session", default=None)
_current: ContextVar[Tuple[Optional[str], Optional[str]]] = ContextVar("crucible_caller", default=(None, None))


def caller_from_env(env: Mapping[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """(caller, source): brunna's ``BRUNNA_CALLER`` (source "platform"),
    else ``CRUCIBLE_CALLER`` from the MCP client's server settings
    ("configured"), else (None, None)."""
    for name, source in (("BRUNNA_CALLER", PLATFORM), ("CRUCIBLE_CALLER", CONFIGURED)):
        if value := (env.get(name) or "").strip():
            return value, source
    return None, None


def renames_from_env(env: Mapping[str, str]) -> Dict[str, str]:
    """{old name: name now} from ``CRUCIBLE_CALLER_RENAMES``
    ("old=new,older=new"), for a project that was renamed: its calls are
    summed as one project's (spend.spend). What each call recorded stays."""
    renames: Dict[str, str] = {}
    for pair in filter(None, (p.strip() for p in (env.get("CRUCIBLE_CALLER_RENAMES") or "").split(","))):
        old, _, new = (part.strip() for part in pair.partition("="))
        if not old or not new:
            raise ValueError(f"CRUCIBLE_CALLER_RENAMES is old=new pairs separated by commas; can't read {pair!r}.")
        renames[old] = new
    return renames


def current_caller() -> Optional[str]:
    return _current.get()[0]


def current_caller_source() -> Optional[str]:
    return _current.get()[1]


def set_caller(caller: Optional[str], source: Optional[str] = None) -> Token:
    return _current.set((caller, source if caller else None))


def reset_caller(token: Token) -> None:
    _current.reset(token)


def current_caller_session() -> Optional[str]:
    """The session the current call came from, or None when it isn't known."""
    return _session.get()


def set_caller_session(session: Any) -> Token:
    """Record the session of what runs from here on. Kept only under a caller
    the platform named: any other client could write what it likes there."""
    known = current_caller_source() == PLATFORM and isinstance(session, str) and session.strip()
    return _session.set(session.strip()[:MAX_SESSION_CHARS] if known else None)


def reset_caller_session(token: Token) -> None:
    _session.reset(token)


class CallerUnknown(ValueError):
    """A model call with no caller, where the process requires one."""


REQUIRED_MESSAGE = (
    "This server calls models only for a known project (CRUCIBLE_REQUIRE_CALLER is set), and nothing says "
    "which project this is. Use The Crucible through brunna (its tools are the-crucible__<tool>), or add "
    "\"CRUCIBLE_CALLER\": \"<your project>\" to this server's env in your MCP client's settings."
)


class CallerRequired:
    """A ModelFactory that refuses to build a model while no caller is
    known, and otherwise is ``inner``. The entry point installs it when
    ``CRUCIBLE_REQUIRE_CALLER`` is set; every model call (answers, helpers,
    reviews, checks, judges) asks a factory, so none slips past, while what
    calls no model (listing, reading, `crucible spend`) still works."""

    def __init__(self, inner: Any):
        self.inner = inner

    def chat(self, model_id: str, toggles: Any = None, **kwargs: Any) -> Any:
        if current_caller() is None:
            raise CallerUnknown(REQUIRED_MESSAGE)
        return self.inner.chat(model_id, toggles, **kwargs)


def required(env: Mapping[str, str]) -> bool:
    return (env.get("CRUCIBLE_REQUIRE_CALLER") or "").strip().lower() in ("1", "true", "yes")


def enter_caller(env: Mapping[str, str]) -> None:
    """What a CLI or MCP entry point does at start: set the caller (and, for
    a CLI run, the session) its environment names and, when the environment requires one, refuse model
    calls without it."""
    set_caller(*caller_from_env(env))
    set_caller_session(env.get(SESSION_ENV))
    if required(env):
        from app.llm.factory import default_model_factory, install_model_factory

        install_model_factory(CallerRequired(default_model_factory()))
