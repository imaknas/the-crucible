"""MCP tasks: a long tool call run in the background at the client's request.

The MCP tasks extension (``io.modelcontextprotocol/tasks``, SEP-2663, on the
2026-07-28 protocol) lets a client mark a ``tools/call`` as one it will
collect later. The server answers at once with a task id, and the client
polls ``tasks/get`` until the task holds the tool's result. A client such as
Claude Code then waits for the task itself and tells the agent when it is
done, instead of the agent holding its turn on the call or polling
``job_status``.

A task here is a job (services/jobs.py): the task id is the job id, so a
task's record is in the database like any job's, and any server on the same
data (the next session's, or the one that replaced this one for an update)
answers ``tasks/get`` for it. The tools that may run as tasks are the ones a
job may run. A call without the client's opt-in, or on an older protocol
where the extension does not exist, runs as it always did, and so does
``start_job``.
"""

from datetime import datetime, timezone
from typing import Any, Callable, Dict, Literal, Optional, Sequence

from fastmcp.exceptions import ToolError
from fastmcp.server.extensions import MethodBinding, ServerExtension, read_client_extension_settings
from fastmcp.utilities.tasks import TASKS_EXTENSION_ID
from mcp.shared.exceptions import MCPError
from mcp_types import RequestParams
from mcp_types.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, MISSING_REQUIRED_CLIENT_CAPABILITY
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, ConfigDict, Field

from app.services.jobs import CANCELLED, DONE, FAILED, KEEP_S, LOST, RUNNING, JobNotFound, Jobs

# How often a client should ask: our tasks take minutes.
POLL_INTERVAL_MS = 5000
TTL_MS = KEEP_S * 1000

TaskStatus = Literal["working", "input_required", "completed", "failed", "cancelled"]


class _Task(BaseModel):
    """The task fields every task result carries (SEP-2663's flat Task)."""

    model_config = ConfigDict(populate_by_name=True)

    task_id: str = Field(serialization_alias="taskId")
    status: TaskStatus
    created_at: str = Field(serialization_alias="createdAt")
    last_updated_at: str = Field(serialization_alias="lastUpdatedAt")
    ttl_ms: Optional[int] = Field(serialization_alias="ttlMs")
    status_message: Optional[str] = Field(default=None, serialization_alias="statusMessage")
    poll_interval_ms: Optional[int] = Field(default=None, serialization_alias="pollIntervalMs")


class CreateTaskResult(_Task):
    """What a tools/call run as a task answers: the task, still working."""

    result_type: Literal["task"] = Field(default="task", serialization_alias="resultType")


class GetTaskResult(_Task):
    """tasks/get: the task, with the tool's result once completed, or the
    error once failed."""

    result_type: Literal["complete"] = Field(default="complete", serialization_alias="resultType")
    result: Optional[Dict[str, Any]] = None
    error: Optional[Dict[str, Any]] = None


class Acknowledged(BaseModel):
    result_type: Literal["complete"] = Field(default="complete", serialization_alias="resultType")


class TaskParams(RequestParams):
    model_config = ConfigDict(populate_by_name=True)

    task_id: str = Field(alias="taskId")


class UpdateTaskParams(TaskParams):
    input_responses: Dict[str, Any] = Field(default_factory=dict, alias="inputResponses")


def _iso(seconds: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat() if seconds is not None else None


class JobTasks(ServerExtension):
    """The tasks extension, with jobs as its tasks. ``refusal`` says why this
    server takes no new task right now (None: it takes them), as start_job
    refuses while the server drains for a new version."""

    identifier = TASKS_EXTENSION_ID

    def __init__(self, jobs: Jobs, refusal: Callable[[], Optional[str]] = lambda: None):
        self.jobs = jobs
        self.refusal = refusal

    def methods(self) -> Sequence[MethodBinding]:
        versions = frozenset(MODERN_PROTOCOL_VERSIONS)
        return [
            MethodBinding("tasks/get", TaskParams, self._get, versions),
            MethodBinding("tasks/cancel", TaskParams, self._cancel, versions),
            MethodBinding("tasks/update", UpdateTaskParams, self._update, versions),
        ]

    async def intercept_tool_call(self, params, context, call_next):
        if params.name not in self.jobs.tools or not self._opted_in(context):
            return await call_next()
        if reason := self.refusal():
            raise ToolError(reason)
        try:
            view = await self.jobs.start(params.name, dict(params.arguments or {}))
        except ValueError as e:
            raise ToolError(str(e))
        record = await self.jobs.get(view["job_id"])
        return CreateTaskResult(**self._task_fields(view, record))

    @staticmethod
    def _opted_in(context) -> bool:
        # The extension exists only on the per-request protocol; on an older
        # handshake a client cannot have opted in.
        request = context.request_context
        return (request is not None and request.protocol_version in MODERN_PROTOCOL_VERSIONS
                and context.client_extension_settings(TASKS_EXTENSION_ID) is not None)

    @staticmethod
    def _require_opt_in(ctx) -> None:
        if read_client_extension_settings(ctx, TASKS_EXTENSION_ID) is None:
            raise MCPError(
                code=MISSING_REQUIRED_CLIENT_CAPABILITY,
                message=f"tasks/* is the tasks extension ({TASKS_EXTENSION_ID}); this request did not declare it.",
                data={"requiredCapabilities": {"extensions": {TASKS_EXTENSION_ID: {}}}},
            )

    async def _read(self, task_id: str):
        try:
            view = await self.jobs.status(task_id)
            record = await self.jobs.get(task_id)
        except JobNotFound:
            raise MCPError(code=INVALID_PARAMS, message=f"Task {task_id} not found. Finished tasks are kept for a week.")
        return view, record

    @staticmethod
    def _task_fields(view: Dict[str, Any], record: Dict[str, Any]) -> Dict[str, Any]:
        created = _iso(record["started_at"])
        return {
            "task_id": view["job_id"],
            "created_at": created,
            "last_updated_at": _iso(record.get("finished_at")) or created,
            "ttl_ms": TTL_MS,
            "poll_interval_ms": POLL_INTERVAL_MS,
            "status": "working",
        }

    async def _get(self, ctx, params: TaskParams) -> GetTaskResult:
        self._require_opt_in(ctx)
        return await self.describe(params.task_id)

    async def describe(self, task_id: str) -> GetTaskResult:
        """What tasks/get answers for the task."""
        view, record = await self._read(task_id)
        fields = self._task_fields(view, record)
        status = view["status"]
        if status == RUNNING:
            return GetTaskResult(**fields)
        if status == DONE:
            return GetTaskResult(**{**fields, "status": "completed"},
                                 result=await self._tool_result(record["tool"], record.get("result")))
        if status == FAILED:
            # The tool refused or failed: what the same call answers when it
            # isn't a task, a result marked as an error.
            error = view["error"] or "failed"
            return GetTaskResult(**{**fields, "status": "completed", "status_message": error},
                                 result={"content": [{"type": "text", "text": error}], "isError": True})
        if status == CANCELLED:
            return GetTaskResult(**{**fields, "status": "cancelled"})
        assert status == LOST, status
        # The server running it ended before it finished.
        return GetTaskResult(**{**fields, "status": "failed", "status_message": view["error"]},
                             error={"code": INTERNAL_ERROR, "message": view["error"]})

    async def _tool_result(self, tool_name: str, value: Any) -> Dict[str, Any]:
        """The tool's return value as the tools/call result it would have
        been, through the tool's own conversion."""
        from mcp_types import CallToolResult

        tool = await self.server.get_tool(tool_name)
        converted = tool.convert_result(value).to_mcp_result()
        if isinstance(converted, CallToolResult):
            result = converted
        elif isinstance(converted, tuple):
            content, structured = converted
            result = CallToolResult(content=content, structured_content=structured)
        else:
            result = CallToolResult(content=converted)
        return result.model_dump(by_alias=True, mode="json", exclude_none=True)

    async def _cancel(self, ctx, params: TaskParams) -> Acknowledged:
        self._require_opt_in(ctx)
        await self._read(params.task_id)
        await self.jobs.cancel(params.task_id)
        return Acknowledged()

    async def _update(self, ctx, params: UpdateTaskParams) -> Acknowledged:
        self._require_opt_in(ctx)
        await self._read(params.task_id)
        raise MCPError(code=INVALID_PARAMS, message=f"Task {params.task_id} asks for no input.")
