"""Work an agent starts now and collects later: a tool call run as a job.

A long tool call (an arena turn of reasoning models, a debate) can outlast
what a client or a platform waits for one call (brunna forwards one for at
most 900 s), and a client that waits on each call runs calls one after
another. A job runs the same tool body as a task of the server process
(services/live.RunRegistry, keyed by job id), so the start returns at once
with an id, several jobs run side by side, and ``job_status`` / ``job_result``
read it later.

A job belongs to the process that runs it: its status and result live in
that process's memory, and when the process ends (its client's session
ends) running jobs are cancelled, each settling what it stored (a debate
is left interrupted). What a job wrote (threads, debates) stays in the
database either way.
"""

import asyncio
import logging
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Dict, List, Optional
from uuid import uuid4

from app.services.live import LiveRun, RunRegistry

log = logging.getLogger(__name__)

RUNNING, DONE, FAILED, CANCELLED = "running", "done", "failed", "cancelled"

# Set inside a job's task: a tool body that waits on models may give them
# longer, since no client is waiting on the call.
_in_job: ContextVar[bool] = ContextVar("crucible_in_job", default=False)


def in_job() -> bool:
    return _in_job.get()
# Finished jobs kept for job_result, oldest dropped first.
KEEP_FINISHED = 200


class JobState:
    """One job's record (a live.RunState): what it runs, its status and,
    once finished, its result or error."""

    def __init__(self, job_id: str, tool: str, arguments: Dict[str, Any], clock: Callable[[], float] = time.time):
        self.job_id, self.tool, self.arguments = job_id, tool, arguments
        self.status = RUNNING
        self.result: Optional[Any] = None
        self.error: Optional[str] = None
        self._clock = clock
        self.started_at = clock()
        self.finished_at: Optional[float] = None

    def record(self, frame: Dict[str, Any]) -> None:
        pass  # a job's caller polls; nothing streams

    def resume(self) -> Optional[Dict[str, Any]]:
        return None

    def finish(self, status: str, result: Any = None, error: Optional[str] = None) -> None:
        self.status, self.result, self.error = status, result, error
        self.finished_at = self._clock()

    def view(self) -> Dict[str, Any]:
        """What job_status answers: small, never the result itself."""
        end = self.finished_at or self._clock()
        return {
            "job_id": self.job_id,
            "tool": self.tool,
            "status": self.status,
            "elapsed_s": round(end - self.started_at, 1),
            "error": self.error,
            # The thread it works on, when the call named one.
            "thread_id": self.arguments.get("thread_id"),
            "session_id": self.arguments.get("session_id"),
        }


class JobNotFound(ValueError):
    pass


class Jobs:
    """This process's jobs. ``tools`` maps the tool names a job may run to
    their bodies (async functions taking the tool's arguments); a body that
    raises fails its job with the message."""

    def __init__(self, tools: Dict[str, Callable[..., Awaitable[Any]]], registry: Optional[RunRegistry] = None,
                 clock: Callable[[], float] = time.time):
        self.tools = tools
        self.registry = registry or RunRegistry()
        self._clock = clock
        self._jobs: Dict[str, JobState] = {}

    def start(self, tool: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if tool not in self.tools:
            raise ValueError(f"A job runs one of: {', '.join(sorted(self.tools))}; not {tool!r}.")
        arguments = dict(arguments or {})
        job_id = f"job-{uuid4().hex[:12]}"
        state = JobState(job_id, tool, arguments, self._clock)
        self._jobs[job_id] = state
        body = self.tools[tool]

        async def run(_run: LiveRun) -> None:
            _in_job.set(True)
            try:
                state.finish(DONE, result=await body(**arguments))
            except asyncio.CancelledError:
                state.finish(CANCELLED, error="cancelled")
                raise
            except TypeError as e:
                state.finish(FAILED, error=f"Arguments don't fit {tool}: {e}")
            except Exception as e:
                # The tool's own errors (a ToolError) are the caller's to read;
                # anything else is kept in the log with where it came from.
                if e.__class__.__name__ != "ToolError":
                    log.exception("[Jobs] %s %s failed", tool, job_id)
                state.finish(FAILED, error=str(e) or e.__class__.__name__)

        self.registry.start(job_id, state, run)
        self._forget_old()
        return state.view()

    def get(self, job_id: str) -> JobState:
        if job_id not in self._jobs:
            raise JobNotFound(
                f"No job {job_id} in this server. A job lives in the server process that started it, "
                "which ends with its client's session; what it wrote is still in the thread or debate."
            )
        return self._jobs[job_id]

    async def wait(self, job_id: str, seconds: float) -> JobState:
        """The job, after waiting up to ``seconds`` for it to finish."""
        state = self.get(job_id)
        live = self.registry.live(job_id)
        if live and seconds > 0:
            await asyncio.wait([run.task for run in live], timeout=seconds)
        return state

    async def cancel(self, job_id: str) -> JobState:
        state = self.get(job_id)
        await self.registry.cancel(job_id)
        return state

    def list(self) -> List[Dict[str, Any]]:
        return [s.view() for s in sorted(self._jobs.values(), key=lambda s: -s.started_at)]

    async def close(self) -> None:
        """The process is ending: cancel what still runs, letting each settle."""
        await self.registry.close()

    def _forget_old(self) -> None:
        finished = sorted((s for s in self._jobs.values() if s.status != RUNNING), key=lambda s: s.finished_at or 0)
        for state in finished[: max(0, len(finished) - KEEP_FINISHED)]:
            self._jobs.pop(state.job_id, None)
