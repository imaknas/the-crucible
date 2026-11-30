"""Taking a new version up without a restart: draining an MCP server.

brunna starts a server at a new version beside this one, sends new calls
to it, and tells this one `notifications/brunna/drain` (params {"v": 1})
on its stdin. This server then takes no new long work (start_job), lets
what it holds finish (tool calls in flight, jobs, late answers), and exits
by itself, at once when it holds nothing (brunna's check gives an idle
server 30 s). Its jobs stay answerable by the new server: their records
are in the database (services/jobs.py).
"""

import asyncio
import logging
from typing import Awaitable, Callable, Optional

log = logging.getLogger(__name__)

METHOD = "notifications/brunna/drain"


class Drain:
    """``busy`` counts what this server still holds; ``exit`` ends the
    process once it holds nothing (the entry point's choice: the same way
    out as SIGTERM, so held debates settle)."""

    def __init__(self, busy: Callable[[], int], exit: Optional[Callable[[], None]] = None, poll_s: float = 1.0):
        self.busy = busy
        self.exit = exit
        self.poll_s = poll_s
        self.draining = False
        self._task: Optional[asyncio.Task] = None

    def begin(self) -> Optional[Awaitable[None]]:
        """Stop taking new long work and exit once idle. A second notice
        changes nothing."""
        if self.draining:
            return None
        self.draining = True
        log.info("[MCP] draining for a new version: %d call(s), job(s) or late answer(s) to finish", self.busy())
        self._task = asyncio.create_task(self._run())
        return self._task

    async def _run(self) -> None:
        while self.busy() > 0:
            await asyncio.sleep(self.poll_s)
        log.info("[MCP] drained; exiting")
        if self.exit is not None:
            self.exit()
