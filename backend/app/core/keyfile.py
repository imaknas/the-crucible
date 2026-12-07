"""The provider keys a .env file gives this process, kept in step with the file.

An entry point used to read backend/.env once, at start. A key changed in the
file afterwards (rotated by hand, or saved from another process) reached
nothing that was already running: on 2026-12-08 every MCP server kept calling
with keys the providers had revoked, until each was restarted. A KeyFile
loads the file the same way and, on refresh(), reads it again when it has
changed (otherwise one stat), so the next model call uses the key the file
now holds.

A name already set in the environment when the file is loaded came from the
real environment, which wins over .env (as load_dotenv): refresh() never
touches it. For the names the file manages, a value removed from the file is
removed from the environment.
"""

import os
import threading
from typing import Callable, Iterable, Mapping, MutableMapping, Optional, Set, Tuple

from dotenv import dotenv_values


class KeyFile:
    def __init__(self, path: str, names: Iterable[str], environ: MutableMapping[str, str] = os.environ,
                 read: Callable[[str], Mapping[str, Optional[str]]] = dotenv_values):
        self.path = path
        self.environ = environ
        self._read = read
        self._names = tuple(names)
        self._managed: Set[str] = set()
        self._stamp: Optional[Tuple[int, int]] = None
        self._lock = threading.Lock()

    def load(self) -> None:
        """Load every variable of the file the environment doesn't already
        have (as load_dotenv), and take over the keys it doesn't."""
        self._managed = {n for n in self._names if not self.environ.get(n)}
        self._stamp = self._stat()
        if self._stamp is None:
            return
        for name, value in self._read(self.path).items():
            if value is not None and name not in self.environ:
                self.environ[name] = value

    def _stat(self) -> Optional[Tuple[int, int]]:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def refresh(self) -> bool:
        """Read the file again if it changed since last read, and set the keys
        it manages to what it now holds. True when it was read again."""
        stamp = self._stat()
        if stamp == self._stamp:
            return False
        with self._lock:
            if stamp == self._stamp:
                return False
            values = self._read(self.path) if stamp is not None else {}
            for name in self._managed:
                value = (values.get(name) or "").strip()
                if value:
                    self.environ[name] = value
                else:
                    self.environ.pop(name, None)
            self._stamp = stamp
        return True
