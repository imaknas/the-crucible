"""Chat transport: POST /chat and the per-thread WebSocket /ws/{thread_id}.

Only delivery lives here; what a turn does is services/chat.py, where it
forks from is services/arena.turn_start, and who owns a running turn is
services/live.py: the server, not the socket.
"""

import asyncio
import json
import logging
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.api.deps import get_graph_app, get_runs
from app.api.outbox import Outbox
from app.registry import DEFAULT_MODEL, display_name, model_color
from app.services.arena import (
    TurnJoin,
    TurnStart,
    join_point,
    question_point,
    synthesis_request,
    turn_start,
)
from app.services.chat import check_message, name_new_thread, stream_turn
from app.services.context import ContextSettings
from app.services.documents import check_documents, turn_documents
from app.services.live import ChatRunState, ChatTurn, LiveRun, RunRegistry
from app.services.runs import SYNTHESIS_TURN, new_turn_id, thread_config

log = logging.getLogger(__name__)

router = APIRouter(tags=["chat"])


class ChatRequest(BaseModel):
    # Required, except with join_turn.
    message: Optional[str] = None
    thread_id: str
    model: str = DEFAULT_MODEL
    toggles: Dict[str, bool] = {}
    documents: Optional[Dict[str, str]] = None
    # Files already saved for the thread (uploaded or attached before).
    document_names: Optional[List[str]] = None
    parent_checkpoint_id: Optional[str] = None
    # Continue after this finished debate (without a parent).
    debate_session_id: Optional[str] = None
    is_deliberation: bool = False
    # Model that writes summaries for this turn; None = the app's default.
    summarizer: Optional[str] = None
    # The person's own system prompt; None = models get no system prompt.
    system_prompt: Optional[str] = None
    # The angle this model answers from (e.g. a review's focus); None = none.
    angle: Optional[str] = None
    # How hard the model reasons (llm/effort.EFFORT_CHOICES); None = its default.
    reasoning_effort: Optional[str] = None
    # Add this model to a turn already answered (its id, or one of its
    # replies' checkpoints): it answers that turn's question; `message` is
    # then ignored (arena.join_point).
    join_turn: Optional[str] = None


@router.post("/chat")
async def chat(request: ChatRequest, graph_app=Depends(get_graph_app)):
    """One non-streaming turn, for REST callers: the same turn as the socket's."""
    context = ContextSettings.from_frame(request.model_dump())
    if problem := context.problem():
        raise HTTPException(status_code=400, detail=problem)
    try:
        if request.join_turn:
            join = await join_point(graph_app, request.thread_id, request.join_turn, request.model,
                                    request.parent_checkpoint_id)
            start = TurnStart(join.parent)
            turn_id, message, is_deliberation = join.turn_id, join.message, join.is_deliberation
            # The files the turn's question went with, unless the request names others.
            named = request.documents is not None or request.document_names is not None
            document_names = request.document_names if named else join.document_names
        else:
            if request.message is None:
                raise ValueError("A message is required (it may be left out only with join_turn).")
            start = await turn_start(graph_app, request.thread_id, request.parent_checkpoint_id,
                                     request.debate_session_id)
            turn_id, message, is_deliberation = new_turn_id(), request.message, request.is_deliberation
            document_names = request.document_names
            check_message(message)
        check_documents(request.documents)
        if document_names is not None:
            await turn_documents(context.apply(thread_config(request.thread_id)), None, document_names)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    end = None
    async for event in stream_turn(
        graph_app,
        request.thread_id,
        start.parent_for(request.model),
        message=message,
        model=request.model,
        toggles=request.toggles,
        documents=request.documents,
        document_names=document_names,
        is_deliberation=is_deliberation,
        context=context,
        turn_id=turn_id,
        joins_turn=bool(request.join_turn),
    ):
        if event["type"] == "end":
            end = event
    if start.new_thread:
        await name_new_thread(request.thread_id, message or "")
    return {
        "messages": end["messages"],
        "thread_id": request.thread_id,
        "checkpoint_id": end["checkpoint_id"],
        "turn_id": turn_id,
        "notices": end["notices"],
    }


@router.websocket("/ws/{thread_id}")
async def chat_socket(websocket: WebSocket, thread_id: str, graph_app=Depends(get_graph_app), runs=Depends(get_runs)):
    await websocket.accept()
    await ChatConnection(websocket, graph_app, thread_id, runs.chat).serve()


class ChatConnection:
    """One browser tab's chat socket for one thread.

    Client frames:  {message, model, toggles, documents | document_names,
                     parent_checkpoint_id, is_deliberation, type?} — one per
                     model (type "synthesis" tags a synthesis turn, and with
                     answer_checkpoint_ids in place of a message synthesizes
                     those replies, hung from their question unless a parent
                     is given: synthesis_mode merge | compare | issues | checklist
                     (with keep_components) | ask (with synthesis_question);
                     debate_session_id, without a parent, continues that
                     finished debate; join_turn, a turn id or one of its
                     replies' checkpoints, adds the model to that answered
                     turn: it answers the turn's own question, so the
                     frame's message is ignored); angle, the angle this
                     model answers from (the turn's other frames may give
                     theirs: the message stays the same for all); or
                     {type: "stop"}, which
                     stops every run on the thread, whichever socket
                     started it.
    Server frames:  stream_start, stream_token, stream_end, stream_stopped,
                    stream_resume, attached, title_update, error.
                    stream_start, stream_end, stream_stopped and a model's
                    error carry the parent_checkpoint_id that model forked
                    from and the turn_id; stream_start also carries the
                    turn's kind ("synthesis" or null) and, for an ordinary
                    turn, its message; stream_end carries the reply's metrics
                    (services/metrics.py) and angle. stream_stopped: the run was
                    stopped before it finished. A joining run's frames
                    carry joins_turn: true and the turn id it joined; its
                    stream_start and resume have no message (the question
                    is already on the thread).

    Runs belong to the server (services/live.py): a reload, a dropped socket
    or a closed tab doesn't stop them, and every socket on the thread gets
    their frames. A socket that connects while runs are live first gets one
    stream_resume per run — {model, parent_checkpoint_id, turn_id,
    model_color, content_so_far, message, kind, turn_models (the models the
    turn asked, in order)} — then ``attached`` {thread_id, runs: [{model,
    turn_id}]}, the runs it was caught up on (sent on every connect, so a
    client knows a reply it was showing has no live run), then live frames.

    Where a frame without a parent forks is turn_start(): each model from its
    own reply in the latest turn. The frontend sends a turn's frames back to
    back and waits for every model before the next turn, so frames that
    arrive while this socket's models are still running belong to the same
    turn: one turn id, and the fork points resolved once, before any of them
    wrote. A join_turn frame is not part of that turn: it has its own
    ChatTurn under the joined turn's id, whose models start with the ones
    that already answered it.
    """

    def __init__(self, websocket: WebSocket, graph_app, thread_id: str, runs: RunRegistry):
        self.websocket = websocket
        self.outbox = Outbox(websocket)
        self.graph_app = graph_app
        self.thread_id = thread_id
        self.runs = runs
        self._turn: Optional[ChatTurn] = None
        # The runs this socket started for its current turn.
        self._turn_runs: List[LiveRun] = []
        # Fork points resolved for this turn, by how the frame asked.
        self._starts: Dict[tuple, TurnStart] = {}
        # Answered turns this socket is adding models to, by turn id.
        self._joins: Dict[str, Tuple[ChatTurn, List[LiveRun]]] = {}

    async def serve(self) -> None:
        writer = asyncio.create_task(self.outbox.drain())
        resumed = self.runs.watch(self.thread_id, self.outbox.deliver)
        self.outbox.deliver({
            "type": "attached",
            "thread_id": self.thread_id,
            "runs": [{"model": run.state.model, "turn_id": run.state.turn.turn_id} for run in resumed],
        })
        try:
            while True:
                raw = await self.websocket.receive_text()
                try:
                    frame = json.loads(raw)
                except json.JSONDecodeError:
                    log.warning(f"[WS] Malformed frame from {self.thread_id}, skipping.")
                    continue
                if frame.get("type") == "stop":
                    await self.runs.cancel(self.thread_id)
                    continue
                await self._start_model(frame)
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("[WS] chat socket failed")
        finally:
            # The runs go on; only this socket stops watching them.
            self.runs.unwatch(self.thread_id, self.outbox.deliver)
            writer.cancel()

    async def _start_model(self, frame: dict) -> None:
        model = frame.get("model", DEFAULT_MODEL)
        if frame.get("join_turn"):
            await self._join_turn(frame, model)
            return
        if self._turn is None or all(run.done for run in self._turn_runs):
            self._turn = ChatTurn(new_turn_id())
            self._turn_runs = []
            self._starts = {}
        turn = self._turn
        try:
            parent = frame.get("parent_checkpoint_id")
            if not parent and frame.get("type") == SYNTHESIS_TURN and frame.get("answer_checkpoint_ids"):
                parent = await question_point(self.graph_app, self.thread_id, frame["answer_checkpoint_ids"][0])
            key = ("checkpoint", parent) if parent else ("debate", frame.get("debate_session_id"))
            if key not in self._starts:
                self._starts[key] = await turn_start(
                    self.graph_app, self.thread_id, parent, None if parent else frame.get("debate_session_id")
                )
            start = self._starts[key]
        except ValueError as e:
            self.outbox.deliver({"type": "error", "message": str(e), "model": model,
                                 "parent_checkpoint_id": frame.get("parent_checkpoint_id")})
            return
        # Every frame about this model's turn names the parent it forked from,
        # so a client can retry a failed model from exactly the same point.
        where = {"model": model, "parent_checkpoint_id": start.parent_for(model), "turn_id": turn.turn_id}
        context = ContextSettings.from_frame(frame)
        if problem := context.problem():
            self.outbox.deliver({"type": "error", "message": problem, **where})
            return
        kind = frame.get("type")
        try:
            if kind != SYNTHESIS_TURN:
                check_message(frame.get("message"))
            check_documents(frame.get("documents"))
        except ValueError as e:
            self.outbox.deliver({"type": "error", "message": str(e), **where})
            return
        turn.models.append(model)
        state = ChatRunState(
            turn, model, where,
            message=None if kind == SYNTHESIS_TURN else frame.get("message"),
            kind=kind,
        )
        graph_app, thread_id, new_thread = self.graph_app, self.thread_id, start.new_thread

        async def body(run: LiveRun) -> None:
            await run_model(run, graph_app, thread_id, frame, context, new_thread)

        self._turn_runs.append(self.runs.start(self.thread_id, state, body))

    async def _join_turn(self, frame: dict, model: str) -> None:
        """One more model's answer to a turn the thread already has
        (arena.join_point): the turn's question, from where it was asked,
        tagged with its id. The others are not asked again."""
        try:
            join: TurnJoin = await join_point(
                self.graph_app, self.thread_id, frame["join_turn"], model, frame.get("parent_checkpoint_id")
            )
            if any(run.state.model == model and run.state.turn.turn_id == join.turn_id
                   for run in self.runs.live(self.thread_id)):
                raise ValueError(f"{display_name(model)} is already answering this turn.")
        except ValueError as e:
            self.outbox.deliver({"type": "error", "message": str(e), "model": model, "joins_turn": True,
                                 "parent_checkpoint_id": frame.get("parent_checkpoint_id")})
            return
        where = {"model": model, "parent_checkpoint_id": join.parent, "turn_id": join.turn_id, "joins_turn": True}
        context = ContextSettings.from_frame(frame)
        if problem := context.problem():
            self.outbox.deliver({"type": "error", "message": problem, **where})
            return
        joined = self._joins.get(join.turn_id)
        if joined is None or all(run.done for run in joined[1]):
            joined = self._joins[join.turn_id] = (ChatTurn(join.turn_id, models=list(join.answered)), [])
        turn, turn_runs = joined
        turn.models.append(model)
        # No message: the question is already on the thread, and a client
        # resuming this run must not show it again.
        state = ChatRunState(turn, model, where, message=None, kind=None)
        named = frame.get("documents") or frame.get("document_names")
        frame = {
            **frame,
            "type": None,
            "message": join.message,
            "is_deliberation": join.is_deliberation,
            **({} if named else {"document_names": join.document_names, "documents": None}),
        }
        graph_app, thread_id = self.graph_app, self.thread_id

        async def body(run: LiveRun) -> None:
            await run_model(run, graph_app, thread_id, frame, context, False)

        turn_runs.append(self.runs.start(self.thread_id, state, body))


async def run_model(run: LiveRun, graph_app, thread_id: str, frame: dict, context: ContextSettings,
                    new_thread: bool) -> None:
    """One model's reply in a chat turn, as frames for whoever watches the
    thread. Runs to the end with or without a socket."""
    state: ChatRunState = run.state
    model, where, turn = state.model, state.where, state.turn
    try:
        message = frame.get("message")
        note = None
        if frame.get("type") == SYNTHESIS_TURN and frame.get("answer_checkpoint_ids"):
            # The answers to synthesize, by checkpoint: the prompt is the
            # backend's, the same one the CLI and MCP synthesis writes.
            ask = await synthesis_request(
                graph_app, thread_id, frame["answer_checkpoint_ids"], frame.get("synthesis_mode") or "merge",
                keep=frame.get("keep_components") or (), question=frame.get("synthesis_question"),
            )
            message, note = ask.prompt, ask.note
        run.emit({"type": "stream_start", **where, "model_color": model_color(model),
                  "kind": state.kind, "message": state.message})
        async for event in stream_turn(
            graph_app,
            thread_id,
            where["parent_checkpoint_id"],
            message=message,
            model=model,
            toggles=frame.get("toggles", {}),
            documents=frame.get("documents") or {},
            document_names=frame.get("document_names"),
            is_deliberation=frame.get("is_deliberation", False),
            context=context,
            turn_kind=frame.get("type"),
            turn_id=turn.turn_id,
            turn_note=note,
            joins_turn=bool(frame.get("join_turn")),
        ):
            if event["type"] == "token":
                run.emit({"type": "stream_token", "token": event["token"], "model": model})
            elif event["type"] == "end":
                run.emit({
                    "type": "stream_end",
                    **where,
                    "messages": event["messages"],
                    "checkpoint_id": event["checkpoint_id"],
                    "attached_documents": event["attached_documents"],
                    "retrieved": event["retrieved"],
                    "notices": event["notices"],
                    "metrics": event["metrics"],
                    "angle": event.get("angle"),
                    "effort": event.get("effort"),
                    "incomplete": event.get("incomplete"),
                })
                if new_thread and not turn.named:
                    turn.named = True
                    first_user = next((m.get("content", "") for m in event["messages"] if m.get("role") == "user"), "")
                    await name_thread(run, thread_id, first_user)
    except asyncio.CancelledError:
        # Stopped (from any tab) or the server is shutting down: tell every
        # watcher, or their cards would stream forever.
        run.emit({"type": "stream_stopped", **where})
        raise
    except Exception as e:
        log.exception(f"[WS] {model} failed")
        run.emit({"type": "error", "message": str(e), **where})


async def name_thread(run: LiveRun, thread_id: str, first_user_message: str) -> None:
    """Title a new thread from its first message and tell the watchers."""
    try:
        title = await name_new_thread(thread_id, first_user_message)
        if title:
            run.emit({"type": "title_update", "thread_id": thread_id, "title": title})
    except Exception as e:
        log.warning(f"[Auto-title] failed: {e}")
