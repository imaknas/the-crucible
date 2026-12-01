"""Work an agent starts now and collects later: a tool call run as a job.

A long tool call (an arena turn of reasoning models, a debate) can outlast
what a client or a platform waits for one call (brunna forwards one for at
most 900 s), and a client that waits on each call runs calls one after
another. A job runs the same tool body as a task of the server process
(services/live.RunRegistry, keyed by job id), so the start returns at once
with an id, several jobs run side by side, and ``job_status`` /
``job_result`` read it later.

A job runs in the process that started it, but its record (status, then
result or error) is kept in the database (core/database.JobRows), so any
server on the same data can answer for it: the next session's, or the one
that took over when this one was drained for an update. The running
process beats a heartbeat into the record; a record still "running" whose
heartbeat has stopped belongs to a process that ended before the job did,
and is reported as "lost". A cancel asked of another process is a flag its
heartbeat picks up. What a job wrote (threads, debates) stays in the
database either way.
"""

import asyncio
import functools
import inspect
import logging
import time
import typing
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Dict, List, Optional
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from app.services.caller import current_caller
from app.services.live import LiveRun, RunRegistry

log = logging.getLogger(__name__)

RUNNING, DONE, FAILED, CANCELLED, LOST = "running", "done", "failed", "cancelled", "lost"
# How often a running job's process says it is alive, and how long a
# silence means it is gone.
BEAT_S = 20
LOST_AFTER_S = 90
# Finished records kept this long.
KEEP_S = 7 * 24 * 3600

# Set inside a job's task: a tool body that waits on models may give them
# longer, since no client is waiting on the call.
_in_job: ContextVar[bool] = ContextVar("crucible_in_job", default=False)


def in_job() -> bool:
    return _in_job.get()


class JobNotFound(ValueError):
    pass


def view(record: Dict[str, Any], now: float) -> Dict[str, Any]:
    """What job_status answers: small, never the result itself."""
    status = record["status"]
    error = record.get("error")
    if status == RUNNING and now - record.get("heartbeat_at", now) > LOST_AFTER_S:
        status = LOST
        error = ("The server process running it ended before it finished; what it wrote so far is in its "
                 "thread or debate (a debate is left interrupted: continue_debate resumes it).")
    end = record.get("finished_at") or now
    arguments = record.get("arguments") or {}
    return {
        "job_id": record["job_id"],
        "tool": record["tool"],
        "status": status,
        "elapsed_s": round(end - record["started_at"], 1),
        "error": error,
        # The thread or debate it works on, when the call named one.
        "thread_id": arguments.get("thread_id"),
        "session_id": arguments.get("session_id"),
    }


@functools.lru_cache(maxsize=None)
def _call_schema(fn: Callable[..., Any]) -> TypeAdapter:
    """A validator of calls to ``fn`` that runs nothing: a function with
    ``fn``'s parameters, defaults and annotations that returns the arguments it
    was given, validated. A direct MCP call validates its arguments through the
    same kind of call schema before the tool runs."""
    target = inspect.unwrap(fn)
    signature = inspect.signature(target)
    hints = typing.get_type_hints(target)

    def probe(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        return dict(signature.bind(*args, **kwargs).arguments)

    probe.__name__ = target.__name__
    probe.__signature__ = signature  # type: ignore[attr-defined]
    probe.__annotations__ = {name: hints.get(name, p.annotation) for name, p in signature.parameters.items()
                             if name in hints or p.annotation is not inspect.Parameter.empty}
    return TypeAdapter(probe)


def call_arguments(fn: Callable[..., Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
    """``arguments`` checked and converted as a direct call of the tool would
    be (\"2\" for an int is 2; a missing or unknown argument is refused), so a
    job runs exactly the call the tool would have run."""
    try:
        return _call_schema(fn).validate_python(arguments)
    except ValidationError as e:
        raise ValueError(str(e)) from None


class _State:
    """A job's live.RunState: nothing streams from a job."""

    def record(self, frame: Dict[str, Any]) -> None:
        pass

    def resume(self) -> Optional[Dict[str, Any]]:
        return None


class Jobs:
    """This process's jobs, recorded in ``store`` (core/database.JobRows).
    ``tools`` maps the tool names a job may run to their bodies (async
    functions taking the tool's arguments); a body that raises fails its job
    with the message."""

    def __init__(self, tools: Dict[str, Callable[..., Awaitable[Any]]], store: Any = None,
                 registry: Optional[RunRegistry] = None, clock: Callable[[], float] = time.time,
                 beat_s: float = BEAT_S):
        if store is None:
            from app.core.database import JobRows

            store = JobRows()
        self.tools = tools
        self.store = store
        self.registry = registry or RunRegistry()
        self._clock = clock
        self._beat_s = beat_s
        self.owner = uuid4().hex
        self._records: Dict[str, Dict[str, Any]] = {}
        self._beat: Optional[asyncio.Task] = None

    async def _save(self, record: Dict[str, Any]) -> None:
        # Off the event loop: another run here may be mid-commit (arena.open_graph).
        await asyncio.to_thread(self.store.save, dict(record))

    async def start(self, tool: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if tool not in self.tools:
            raise ValueError(f"A job runs one of: {', '.join(sorted(self.tools))}; not {tool!r}.")
        arguments = call_arguments(self.tools[tool], dict(arguments or {}))
        now = self._clock()
        record = {"job_id": f"job-{uuid4().hex[:12]}", "tool": tool, "arguments": arguments, "status": RUNNING,
                  "result": None, "error": None, "caller": current_caller(), "owner": self.owner,
                  "started_at": now, "finished_at": None, "heartbeat_at": now}
        await asyncio.to_thread(self.store.forget_before, now - KEEP_S)
        await self._save(record)
        self._records[record["job_id"]] = record
        body = self.tools[tool]

        async def finish(status: str, result: Any = None, error: Optional[str] = None) -> None:
            record.update(status=status, result=result, error=error, finished_at=self._clock(),
                          heartbeat_at=self._clock())
            await asyncio.shield(self._save(record))

        async def run(_run: LiveRun) -> None:
            _in_job.set(True)
            try:
                result = await body(**arguments)
            except asyncio.CancelledError:
                await finish(CANCELLED, error="cancelled")
                raise
            except TypeError as e:
                await finish(FAILED, error=f"Arguments don't fit {tool}: {e}")
            except Exception as e:
                # The tool's own errors (a ToolError) are the caller's to read;
                # anything else is kept in the log with where it came from.
                if e.__class__.__name__ != "ToolError":
                    log.exception("[Jobs] %s %s failed", tool, record["job_id"])
                await finish(FAILED, error=str(e) or e.__class__.__name__)
            else:
                await finish(DONE, result=result)

        self.registry.start(record["job_id"], _State(), run)
        self._ensure_heartbeat()
        return self._view(record)

    def _view(self, record: Dict[str, Any]) -> Dict[str, Any]:
        # A job this process is running is alive, whatever its heartbeat
        # says: the heartbeat tells other processes so, and this process's
        # copy of the record is never re-read from the database.
        if self.registry.live(record["job_id"]):
            record = {**record, "heartbeat_at": self._clock()}
        return view(record, self._clock())

    async def get(self, job_id: str) -> Dict[str, Any]:
        """The job's record: this process's when it runs here, else the database's."""
        if job_id in self._records:
            return self._records[job_id]
        record = await asyncio.to_thread(self.store.get, job_id)
        if record is None:
            raise JobNotFound(f"No job {job_id}. Finished jobs are kept for a week.")
        return record

    async def status(self, job_id: str, wait_s: float = 0) -> Dict[str, Any]:
        """The job's view, after waiting up to ``wait_s`` for it to finish."""
        deadline = self._clock() + max(0.0, wait_s)
        live = self.registry.live(job_id)
        if live and wait_s > 0:
            await asyncio.wait([run.task for run in live], timeout=wait_s)
        record = await self.get(job_id)
        # Running in another process: read again until it finishes or time is up.
        while not live and view(record, self._clock())["status"] == RUNNING and self._clock() < deadline:
            await asyncio.sleep(min(1.0, max(0.0, deadline - self._clock())))
            record = await self.get(job_id)
        return self._view(record)

    async def cancel(self, job_id: str) -> Dict[str, Any]:
        if self.registry.live(job_id):
            await self.registry.cancel(job_id)
        else:
            record = await self.get(job_id)
            if record["status"] == RUNNING:
                # Another process runs it: its heartbeat picks this up.
                await asyncio.to_thread(self.store.request_cancel, job_id)
        return await self.status(job_id)

    async def list(self) -> List[Dict[str, Any]]:
        """The calling project's jobs, newest first."""
        records = await asyncio.to_thread(self.store.for_caller, current_caller())
        return [self._view(self._records.get(r["job_id"], r)) for r in records]

    def _ensure_heartbeat(self) -> None:
        if self._beat is None or self._beat.done():
            self._beat = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self._beat_s)
            running = [job_id for job_id in self._records if self.registry.live(job_id)]
            if not running:
                continue
            try:
                stop = await asyncio.to_thread(self.store.beat, running, self._clock())
            except Exception:
                log.exception("[Jobs] heartbeat failed")
                continue
            for job_id in stop:
                await self.registry.cancel(job_id)

    def running(self) -> int:
        """How many of this process's jobs still run."""
        return sum(1 for job_id in self._records if self.registry.live(job_id))

    async def close(self) -> None:
        """The process is ending: cancel what still runs, letting each settle."""
        await self.registry.close()
        if self._beat is not None:
            self._beat.cancel()
