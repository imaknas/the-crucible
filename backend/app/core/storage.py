"""Where the app keeps what it stores: one value, chosen by the entry point.

The SQLite database (checkpoints, titles, debates, documents), the upload
directory, the Chroma directory and the .env file used to be module globals
read from the environment at import, and the experiment harness rewrote one
of them to point a run elsewhere. Now an entry point builds a Storage
(`Storage.from_env()` for the app) and sets it for what it runs:

- the server: `create_app(storage=...)` keeps it on `app.state.storage` and
  sets it for every request and socket (main.StorageMiddleware);
- the CLI and the MCP server: once at startup;
- tests: per test (tests/conftest.py).

Code that stores something asks `current_storage()`. Nothing falls back to
the environment on its own: a run that was never given a storage fails
saying so, instead of quietly writing to the app's real database.
"""

import os
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from typing import Mapping, Optional

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


# Set by brunna when it runs the app as a service: an absolute, writable
# folder for everything the app keeps. The code folder is read-only then,
# and the provider keys arrive as environment variables, with no .env.
SERVICE_STATE_VAR = "BRUNNA_SERVICE_STATE"

# Set by brunna when it runs this project's own service from a prepared,
# read-only copy of one version: the project's live folder, which holds what
# git doesn't (backend/.env, the database, uploads, the search index).
SERVICE_FOLDER_VAR = "BRUNNA_SERVICE_FOLDER"


class MissingData(RuntimeError):
    """The live folder a copy was pointed at lacks what the app keeps there."""


def _home(environ: Mapping[str, str]) -> str:
    """Where the .env and the stored data are: beside the code, unless it
    runs from a copy."""
    live = environ.get(SERVICE_FOLDER_VAR)
    return os.path.join(live, "backend") if live else _BACKEND


def _kept(environ: Mapping[str, str], name: str) -> str:
    """A file of the app's home. A copy never starts without it: it would
    answer from an empty database, or without keys, and look like it works."""
    path = os.path.join(_home(environ), name)
    if environ.get(SERVICE_FOLDER_VAR) and not os.path.isfile(path):
        raise MissingData(f"{path} is missing. {SERVICE_FOLDER_VAR} must name the project folder whose backend/ "
                          "holds the app's .env and database.")
    return path


def env_file(environ: Mapping[str, str] = os.environ) -> Optional[str]:
    """The .env an entry point loads keys from: backend/.env (the live
    folder's, for a copy), or None when the app runs as an installed service."""
    return None if environ.get(SERVICE_STATE_VAR) else _kept(environ, ".env")


@dataclass(frozen=True)
class Storage:
    db_path: str
    upload_dir: str
    chroma_dir: str
    # The .env file keys are read from and written to; None when keys come
    # only from the environment (run as a brunna service).
    env_path: Optional[str]

    @classmethod
    def from_env(cls, environ: Mapping[str, str] = os.environ) -> "Storage":
        """The app's own locations: backend/ (the live folder's, for a copy:
        SERVICE_FOLDER_VAR), or the state folder brunna gives an installed
        service (SERVICE_STATE_VAR), unless DATABASE_PATH, UPLOAD_DIR or
        CHROMA_DIR say otherwise (Docker, the e2e fixture)."""
        state = environ.get(SERVICE_STATE_VAR)
        root = state or _home(environ)
        database = "checkpoints.sqlite"
        return cls(
            db_path=environ.get("DATABASE_PATH") or (os.path.join(state, database) if state else _kept(environ, database)),
            upload_dir=environ.get("UPLOAD_DIR") or os.path.join(root, "uploads"),
            chroma_dir=environ.get("CHROMA_DIR") or os.path.join(root, "chroma_db"),
            env_path=env_file(environ),
        )

    @property
    def plan_path(self) -> str:
        """The ChatGPT sign-in (llm/chatgpt_plan.py), beside the database: a
        run pointed at a database of its own (an experiment) has none."""
        return os.path.join(os.path.dirname(os.path.abspath(self.db_path)), "chatgpt-plan.json")

    @property
    def google_plan_path(self) -> str:
        """Whether Gemini answers use a Google AI plan (llm/google_plan.py)."""
        return os.path.join(os.path.dirname(os.path.abspath(self.db_path)), "google-plan.json")

    @property
    def google_plan_home(self) -> str:
        """The home folder Google's CLI runs in: its sign-in and sessions."""
        return os.path.join(os.path.dirname(os.path.abspath(self.db_path)), "google-plan-home")

    @property
    def grok_plan_path(self) -> str:
        """Whether Grok answers use an X subscription (llm/grok_plan.py)."""
        return os.path.join(os.path.dirname(os.path.abspath(self.db_path)), "grok-plan.json")

    @property
    def grok_plan_home(self) -> str:
        """The home folder xAI's CLI runs in: its sign-in and sessions."""
        return os.path.join(os.path.dirname(os.path.abspath(self.db_path)), "grok-plan-home")

    def under(self, root: str) -> "Storage":
        """Every location inside ``root`` (a scratch area for a run)."""
        return replace(
            self,
            db_path=os.path.join(root, "checkpoints.sqlite"),
            upload_dir=os.path.join(root, "uploads"),
            chroma_dir=os.path.join(root, "chroma_db"),
            env_path=os.path.join(root, ".env"),
        )


_current: ContextVar[Optional[Storage]] = ContextVar("crucible_storage", default=None)


class NoStorage(RuntimeError):
    pass


def current_storage() -> Storage:
    storage = _current.get()
    if storage is None:
        raise NoStorage(
            "No storage was set for this run: an entry point sets one "
            "(create_app, the CLI, the MCP server, or set_storage)."
        )
    return storage


def has_storage() -> bool:
    return _current.get() is not None


def set_storage(storage: Storage) -> Token:
    """Use ``storage`` from here on in this context (tasks started from it
    inherit it). Returns the token that undoes it (``reset_storage``)."""
    return _current.set(storage)


def reset_storage(token: Token) -> None:
    _current.reset(token)
