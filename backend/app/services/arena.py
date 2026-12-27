"""Arena and synthesis runs, and the entry points the CLI and the MCP server share.

Every turn here is chat.stream_turn, the same turn the web UI runs over its
socket, so a feature of a turn (attached documents, Deliberation, a branch
point, a tagged synthesis) exists for every client at once.
"""

import asyncio
import logging
import re
import sys
from contextlib import AsyncExitStack, asynccontextmanager, redirect_stdout
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.registry import DEFAULT_ARENA_MODELS, FAMILY_META, MODEL_REGISTRY, REVIEWER_MODELS, display_name, family_of
from app.core import database as db
from app.core.storage import current_storage
from app.llm import has_credentials
from app.llm.providers import unstreamed
from app.services.chat import check_message, node_checkpoint, stream_turn, thread_state_map
from app.services.graph import workflow
from app.llm.effort import timeout_factor
from app.services.message_format import reply_angle, reply_effort, reply_incomplete
from app.services.metrics import call_entry, message_metrics, snapshot_day, usage_summary, utc_day
from app.services.context import DEFAULT_CONTEXT, ContextSettings
from app.services.documents import check_documents
from app.services.referee import default_synthesizer
from app.services.synthesis import (
    build_synthesis_prompt,
    component_request,
    parse_components,
    synthesis_framing,
)
from app.services.runs import (
    AUTHOR_KEY,
    SYNTHESIS_ANSWERS_KEY,
    SYNTHESIS_LABELS_KEY,
    SYNTHESIS_MODE_KEY,
    SYNTHESIS_QUESTION_KEY,
    SYNTHESIS_TURN,
    TURN_ID_KEY,
    fork_point,
    new_turn_id,
    thread_config,
)
from app.utils.helpers import extract_text

# Overall budget for one arena turn someone waits on (longer from medium effort:
# effort.timeout_factor); models still running after it are cancelled, or
# kept to finish (LateAnswers), and reported as timed out.
ARENA_TIMEOUT_SECONDS = 300
# The same turn when nobody waits on the call: an MCP job or task, a call the
# platform keeps in the background, a case's replay. At any effort: Grok 4.7
# takes 8 to 12 minutes at the median and up to 27, Gemini 4 Carbon 10
# (2026-12, 50 reviews), so 15 minutes reported answers as timed out that
# arrived soon after, and callers asked again. A call that hangs ends sooner
# by its own limits (chat.STALL_SECONDS, providers.CallTimeout).
BACKGROUND_ARENA_TIMEOUT_SECONDS = 45 * 60


log = logging.getLogger(__name__)

# How long a kept call may run, counted from the start of its turn: a call
# that hangs (a provider connection that never answers or closes) would
# otherwise be held for good, and a draining server waits for it.
LATE_LIMIT_SECONDS = 60 * 60


class LateAnswers:
    """Model calls an arena turn stopped waiting for, kept running.

    A call can't be stopped half way (it runs on a worker thread), so the
    provider bills it to the end either way; kept, its reply is written into
    the turn it belongs to when it arrives, with its cost, instead of being
    thrown away. A kept call still running ``limit_s`` after its turn
    started is stopped, and writes nothing. Holds the tasks (an
    unreferenced task may be collected) for the process that owns them:
    ``close`` cancels what is still running when that process ends."""

    def __init__(self, limit_s: Optional[float] = None) -> None:
        self.limit_s = limit_s
        self._tasks: set = set()
        self._kept: list = []

    @property
    def limit_seconds(self) -> float:
        # Read at call time, like ARENA_TIMEOUT_SECONDS.
        return LATE_LIMIT_SECONDS if self.limit_s is None else self.limit_s

    def left(self, started: float) -> float:
        """Seconds a call of a turn started at ``started`` (loop time) may
        still run once kept."""
        return started + self.limit_seconds - asyncio.get_running_loop().time()

    def keep(self, tasks: Dict[str, "asyncio.Task"], started: float) -> None:
        """Keep each model's task until it ends or the limit is reached."""
        loop = asyncio.get_running_loop()
        left = max(0.0, self.left(started))
        for model, task in tasks.items():
            self._tasks.add(task)
            self._kept.append((model, task))
            task.add_done_callback(self._tasks.discard)
            timer = loop.call_later(left, self._stop, model, task)
            task.add_done_callback(lambda _t, timer=timer: timer.cancel())

    def _stop(self, model: str, task: "asyncio.Task") -> None:
        if not task.done():
            log.warning("[Arena] %s still answering %.0f s after its turn started: stopped", model, self.limit_seconds)
            task.cancel()

    async def settle(self) -> List[Dict[str, Any]]:
        """Wait for every kept call and return how each ended: its ``end``
        event ({model, content, checkpoint_id, error, metrics, …}), or for
        one stopped at the limit an ``end`` with that error. For a process
        that ends with its command (the CLI): it waits rather than throw
        away an answer it is paying for."""
        kept, self._kept = self._kept, []
        results = await asyncio.gather(*(t for _, t in kept), return_exceptions=True)
        ended = []
        for (model, _), r in zip(kept, results):
            if isinstance(r, dict):
                ended.append(r)
            elif isinstance(r, asyncio.CancelledError):
                ended.append({"type": "end", "model": model, "content": "", "checkpoint_id": None,
                              "error": f"stopped: still answering {self.limit_seconds / 60:.0f} minutes after the turn started"})
        return ended

    @property
    def running(self) -> int:
        return len(self._tasks)

    @asynccontextmanager
    async def holding(self, resource):
        """Enter ``resource`` (the graph a turn writes through) and close it
        once every call kept meanwhile has ended, not when the block does: a
        kept call writes its reply through it when it arrives. MCP's
        invoke_arena returns long before; closing the graph with it left
        every late reply unwritten, billed all the same."""
        stack = AsyncExitStack()
        value = await stack.enter_async_context(resource)
        start = len(self._kept)
        try:
            yield value
        finally:
            kept = [task for _, task in self._kept[start:] if not task.done()]
            if kept:
                closer = asyncio.create_task(self._close_after(kept, stack))
                self._tasks.add(closer)
                closer.add_done_callback(self._tasks.discard)
            else:
                await stack.aclose()

    @staticmethod
    async def _close_after(tasks, stack: AsyncExitStack) -> None:
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await stack.aclose()

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def stdout_to_stderr():
    """Send the graph's diagnostic print() output to stderr.

    The nodes log with print(); on stdout that corrupts CLI JSON output and,
    worse, the MCP stdio protocol stream.
    """
    return redirect_stdout(sys.stderr)


@asynccontextmanager
async def open_graph():
    """A compiled graph on the shared SQLite checkpointer, closed on exit."""
    # Off the event loop: init_db writes (migrations), and another run on
    # this loop (an MCP job beside this one) may be between a checkpoint
    # INSERT and its commit, which a write on the loop waits on for good.
    from app.services.data_import import importing

    if importing(current_storage()):
        raise ValueError("The Crucible's data is being imported right now (crucible import-data); try again once it is done.")
    await asyncio.to_thread(db.init_db)
    async with AsyncSqliteSaver.from_conn_string(current_storage().db_path) as saver:
        await saver.setup()
        yield workflow.compile(checkpointer=saver)


# ─── Models ──────────────────────────────────────────────────────


def key_available(model_id: str) -> bool:
    return has_credentials(model_id)


def resolve_models(models: Optional[List[str]] = None) -> List[str]:
    """Validate explicitly requested models, or pick defaults that have keys.

    Raises ValueError with a message meant for the caller (CLI user or agent).
    """
    if models:
        unknown = [m for m in models if m not in MODEL_REGISTRY]
        if unknown:
            current = [m for m, cfg in MODEL_REGISTRY.items() if cfg.get("desc") != "Legacy"]
            raise ValueError(
                f"Invalid model(s): {', '.join(unknown)}. "
                f"Available: {', '.join(current)} (list them with `crucible models` / list_models)."
            )
        keyless = [m for m in models if not key_available(m)]
        if keyless:
            raise ValueError(f"No API key configured for: {', '.join(keyless)}")
        return list(dict.fromkeys(models))

    chosen = [m for m in DEFAULT_ARENA_MODELS if m in MODEL_REGISTRY and key_available(m)]
    if not chosen:
        chosen = [m for m in MODEL_REGISTRY if key_available(m)][:1]
    if not chosen:
        raise ValueError(
            "No API keys found. Set at least one of: "
            + ", ".join(meta["env_key"] for meta in FAMILY_META.values())
        )
    return chosen


def resolve_panel(models: Optional[List[str]] = None, author: Optional[str] = None) -> List[str]:
    """resolve_models, with the ``author`` (the model that wrote what the
    answers review) left out of the default models: a model rarely finds its
    own mistakes. Named models are kept as named, the author too
    (panel_warnings says so). ValueError as resolve_models, or when the
    author was the only default model with a key."""
    resolved = resolve_models(models)
    if models or not author:
        return resolved
    left = [m for m in resolved if m != author]
    if not left:
        raise ValueError(f"The only default model with an API key is the author, {display_name(author)}: name the reviewers.")
    return left


def _names(models: Sequence[str]) -> str:
    return ", ".join(display_name(m) for m in models)


def panel_warnings(
    requested: Optional[Sequence[str]],
    answering: Sequence[str],
    synthesizer: Optional[str] = None,
    author: Optional[str] = None,
) -> List[str]:
    """What weakens a set of answers as independent evidence, said where the
    run is reported (a note in the CLI, a JSON ``warnings`` list, MCP), never a
    refusal: one model with no synthesis is an ordinary chat turn.

    - the default models were asked for and some had no key, so fewer answer
      than the caller may think;
    - several answers come from one provider, whose mistakes tend to be alike;
    - the synthesizer also answered, and models favour text they wrote;
    - with an ``author`` (the model that wrote what is reviewed): it reviews
      itself, reviewers or the synthesizer share its provider (their
      mistakes tend to match its own), or its provider is unknown."""
    warnings = []
    if not requested:
        missing = [m for m in DEFAULT_ARENA_MODELS if m in MODEL_REGISTRY and m not in answering and m != author]
        if missing:
            warnings.append(f"No API key for {_names(missing)}: answering with {_names(answering)} only.")
    families = {MODEL_REGISTRY[m]["family"] for m in answering if m in MODEL_REGISTRY}
    if len(answering) > 1 and len(families) == 1:
        label = FAMILY_META.get(next(iter(families)), {}).get("label", next(iter(families)))
        warnings.append(
            f"Every answer comes from one provider ({label}): their mistakes tend to be alike, "
            "so agreement between them is weak evidence."
        )
    if synthesizer and synthesizer in answering:
        warnings.append(
            f"{display_name(synthesizer)} writes the synthesis and also answered: models tend to favour "
            "text they wrote. A model from a provider that didn't answer reads them without its own among them."
        )
    if author:
        warnings.extend(_author_warnings(author, answering, synthesizer))
    return warnings


def _author_warnings(author: str, answering: Sequence[str], synthesizer: Optional[str]) -> List[str]:
    family = family_of(author)
    if family is None:
        return [f"The author, {author}, isn't a model this app knows, so reviewers from its provider can't be pointed out."]
    label = FAMILY_META.get(family, {}).get("label", family)
    warnings = []
    if author in answering:
        warnings.append(f"{display_name(author)} wrote what is being reviewed and reviews it too: a model rarely finds its own mistakes.")
    kin = [m for m in answering if m != author and family_of(m) == family]
    if kin:
        warnings.append(
            f"{_names(kin)} {'comes' if len(kin) == 1 else 'come'} from the author's provider ({label}): "
            "their mistakes tend to match its own."
        )
    if synthesizer and family_of(synthesizer) == family:
        who = "is the author" if synthesizer == author else f"comes from the author's provider ({label})"
        warnings.append(f"{display_name(synthesizer)} writes the synthesis and {who}.")
    return warnings


def list_models(day: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every registered model: id, name, family, whether it is kept only for
    old threads (legacy), whether its key is set, whether it can search the
    web, which reasoning efforts it takes (None: not verified yet), its
    context window as the provider reports it, and its price in USD
    per million tokens on ``day`` (default: today; from the providers'
    pricing pages, catalog/prices.py; None for an unpriced model). Also how
    its provider positions it (``tier``: top, high, mid or fast, and
    ``positioning``: the provider's words, page and date checked, from its
    model overview page, catalog/positioning.py; None where the page says
    nothing) and whether it is the reviewer to suggest from its family
    (registry.REVIEWER_MODELS), and a ``note`` on using it learned here
    (registry; None for most)."""
    import datetime

    from app.catalog import PriceBook, load_catalog, load_positioning, load_prices

    try:
        catalog = load_catalog()
    except Exception:
        catalog = None
    prices = PriceBook(load_prices(), day or datetime.date.today().isoformat())
    positioning = load_positioning()
    reviewers = set(REVIEWER_MODELS.values())

    def placed(model_id: str) -> Optional[Dict[str, str]]:
        p = positioning.get(model_id)
        return {"says": p.says, "source": p.source, "checked": p.checked} if p else None

    return [
        {
            "id": model_id,
            "name": cfg.get("name", model_id),
            "family": cfg.get("family"),
            "legacy": cfg.get("desc") == "Legacy",
            "key_available": key_available(model_id),
            "native_search": bool(cfg.get("native_search")),
            "context_window": _context_window(catalog, model_id),
            "price_per_mtok": _price(prices, model_id),
            # Which reasoning efforts it takes; None until verified (catalog-sync).
            "reasoning_efforts": _efforts(catalog, model_id),
            "tier": positioning[model_id].tier if model_id in positioning else None,
            "positioning": placed(model_id),
            "recommended_reviewer": model_id in reviewers,
            "note": cfg.get("note"),
        }
        for model_id, cfg in MODEL_REGISTRY.items()
    ]


def _price(prices, model_id: str) -> Optional[Dict[str, Optional[float]]]:
    price = prices.price(model_id)
    return {"input": price.input, "output": price.output, "cached_input": price.cached_input} if price else None


def _efforts(catalog, model_id: str) -> Optional[List[str]]:
    from app.llm.effort import available_choices, model_levels

    if catalog is None:
        return None
    return available_choices(model_levels(model_id, catalog=lambda: catalog))


def _context_window(catalog, model_id: str) -> Optional[int]:
    entry = catalog.get(model_id.lower()) if catalog is not None else None
    return entry.input_limit if entry is not None else None


# ─── One model's turn ────────────────────────────────────────────


async def model_turn(
    graph_app,
    thread_id: str,
    parent_checkpoint_id: Optional[str],
    model: str,
    prompt: Optional[str],
    toggles: Optional[Mapping[str, bool]] = None,
    context: ContextSettings = DEFAULT_CONTEXT,
    *,
    documents: Optional[Mapping[str, str]] = None,
    document_names: Optional[Sequence[str]] = None,
    is_deliberation: bool = False,
    turn_kind: Optional[str] = None,
    turn_id: Optional[str] = None,
    turn_note: Optional[Mapping[str, str]] = None,
    joins_turn: bool = False,
    configurable: Optional[Mapping[str, Any]] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """chat.stream_turn as model-tagged events: ``token`` {model, token}, then
    ``end`` {model, content, checkpoint_id, error, turn_id,
    attached_documents, retrieved, notices, metrics, angle}. Raises on failure."""
    async for event in stream_turn(
        graph_app,
        thread_id,
        parent_checkpoint_id,
        message=prompt,
        model=model,
        toggles=toggles,
        documents=documents,
        document_names=document_names,
        is_deliberation=is_deliberation,
        context=context,
        turn_kind=turn_kind,
        turn_id=turn_id,
        turn_note=turn_note,
        with_path=False,
        joins_turn=joins_turn,
        configurable=configurable,
    ):
        if event["type"] == "token":
            yield {"type": "token", "model": model, "token": event["token"]}
        elif event["type"] == "end":
            yield {**event, "model": model, "error": None}


class TurnStart:
    """Where each model's turn forks from.

    ``parents`` names a checkpoint per model; any other model forks from
    ``default``. ``new_thread`` says the thread had no checkpoints."""

    def __init__(self, default: str, parents: Optional[Mapping[str, str]] = None, new_thread: bool = False):
        self.default = default
        self.parents = dict(parents or {})
        self.new_thread = new_thread

    def parent_for(self, model: str) -> str:
        return self.parents.get(model, self.default)


async def turn_start(
    graph_app,
    thread_id: str,
    checkpoint_id: Optional[str] = None,
    after_debate: Optional[str] = None,
) -> TurnStart:
    """Where a turn forks from:
    - ``checkpoint_id``: every model from there (it must exist);
    - ``after_debate``: the record of that finished debate on this thread
      (debate.continue_from_debate), or the newest turn after it;
    - neither: each model from its own reply in the latest turn, so models
      that answered side by side keep their own conversations; a model with
      no reply there (newly added, or it failed) from the latest answer.
    """
    if after_debate:
        if checkpoint_id:
            raise ValueError("Pass a checkpoint or a debate to continue, not both.")
        from app.services.debate import continue_from_debate

        session = db.get_debate_session(after_debate)
        if not session:
            raise ValueError(f"Debate session {after_debate} not found.")
        if session["parent_thread_id"] != thread_id:
            raise ValueError(f"Debate session {after_debate} belongs to thread {session['parent_thread_id']}, not {thread_id}.")
        record = await continue_from_debate(graph_app, after_debate)
        return TurnStart(await _latest_below(graph_app, thread_id, record))
    if checkpoint_id:
        parent, new_thread = await fork_point(graph_app, thread_id, checkpoint_id)
        return TurnStart(parent, new_thread=new_thread)
    head, new_thread = await fork_point(graph_app, thread_id, None)
    if new_thread:
        return TurnStart(head, new_thread=True)
    states = await thread_state_map(graph_app, thread_id)
    # The tree's id for the head, like every other id handed out.
    head = node_checkpoint(states[head], states) if head in states else head
    return TurnStart(head, await _latest_turn_replies(graph_app, thread_id, head))


async def _latest_turn_replies(graph_app, thread_id: str, head: str) -> Dict[str, str]:
    """{model: its reply's checkpoint} for the turn the head belongs to.
    Threads written before turns were tagged have no turn: empty."""
    states = await thread_state_map(graph_app, thread_id)
    head_state = states.get(head)
    turn = (getattr(head_state, "metadata", None) or {}).get(TURN_ID_KEY)
    if not turn:
        return {}
    return {model: node_checkpoint(snapshot, states) for model, snapshot in _turn_replies(states, turn).items()}


def _ends_on_reply(snapshot) -> bool:
    messages = (snapshot.values or {}).get("messages", []) if snapshot else []
    return bool(messages) and getattr(messages[-1], "type", "") == "ai"


def _turn_replies(states: Mapping[str, Any], turn: str) -> Dict[str, Any]:
    """{model: the final checkpoint of its newest reply} in turn ``turn``,
    syntheses left out, in the order the models answered (so "the first
    answer" is stable)."""
    from app.services.tree import is_synthesis_reply

    newest: Dict[str, Any] = {}
    for snapshot in states.values():
        if (snapshot.metadata or {}).get(TURN_ID_KEY) != turn or snapshot.next:
            continue
        if not _ends_on_reply(snapshot) or is_synthesis_reply(snapshot):
            continue
        model = snapshot.values.get("active_peer")
        if model and (model not in newest or (snapshot.created_at or "") > (newest[model].created_at or "")):
            newest[model] = snapshot
    return dict(sorted(newest.items(), key=lambda item: item[1].created_at or ""))


class TurnJoin:
    """One more model's answer to a turn already answered (join_point):
    the turn, where the model forks, and the question as the turn's models
    were asked it."""

    def __init__(self, turn_id: str, parent: str, message: str, *, is_deliberation: bool = False,
                 document_names: Sequence[str] = (), answered: Sequence[str] = ()):
        self.turn_id = turn_id
        # The checkpoint the turn's question was asked from, on the branch of
        # the reply the join was named by (or the turn's first reply).
        self.parent = parent
        self.message = message
        self.is_deliberation = is_deliberation
        # The files the turn's question went with.
        self.document_names = list(document_names)
        # The models that answered the turn, in the order they did.
        self.answered = list(answered)


async def join_point(
    graph_app,
    thread_id: str,
    turn: str,
    model: str,
    parent_checkpoint_id: Optional[str] = None,
) -> TurnJoin:
    """Where ``model`` answers a turn the thread already has, without asking
    the turn's other models again.

    ``turn`` is the turn's id, or the checkpoint of one of its replies: the
    new answer then goes on that reply's branch (beside the reply on screen),
    else on the branch of the turn's first reply. It forks from where that
    branch asked the question, with the question's own text, Deliberation
    and attached files; ``parent_checkpoint_id`` pins another fork point.
    The run is tagged with the turn's id (one more of its answers) and as a
    join (runs.JOINED_KEY: the thread's head passes over it).

    ValueError, with a message for the caller: an unknown model or one
    without a key, a turn the thread doesn't have, a reply written before
    turns were recorded, a synthesis, and a model that already answered the
    turn.
    """
    resolve_models([model])
    states = await thread_state_map(graph_app, thread_id)
    anchor = states.get(turn)
    if anchor is not None:
        from app.services.tree import is_synthesis_reply

        if not _ends_on_reply(anchor):
            raise ValueError(f"Checkpoint {turn} is not a reply; name one of the turn's replies, or its turn id.")
        if is_synthesis_reply(anchor):
            raise ValueError("That reply is a synthesis; add a model to the turn whose answers it combines.")
        turn_id = (anchor.metadata or {}).get(TURN_ID_KEY)
        if not turn_id:
            raise ValueError(
                f"Reply {turn} was written before turns were recorded; ask the model from the question's "
                "checkpoint instead (--from / parent_checkpoint_id)."
            )
    else:
        turn_id = turn
    replies = _turn_replies(states, turn_id)
    if not replies:
        raise ValueError(f"Turn {turn} not found on thread {thread_id}.")
    if model in replies:
        raise ValueError(f"{display_name(model)} already answered this turn.")
    anchor = anchor if anchor is not None else next(iter(replies.values()))

    asked = _question_of(anchor, states)
    if asked is None:
        raise ValueError(f"No question precedes the replies of turn {turn_id}.")
    if parent_checkpoint_id:
        parent, _ = await fork_point(graph_app, thread_id, parent_checkpoint_id)
    else:
        parent = node_checkpoint(states[asked.parent_config["configurable"]["checkpoint_id"]], states)
    # As the question was asked: the draft resets is_deliberation on the reply.
    values = asked.values or {}
    return TurnJoin(
        turn_id,
        parent,
        extract_text(asked.values["messages"][-1].content),
        is_deliberation=bool(values.get("is_deliberation")),
        document_names=values.get("attached_documents") or (),
        answered=list(replies),
    )


def _question_of(reply, states: Mapping[str, Any]):
    """The first checkpoint ending on the question ``reply`` answers (the
    tree's node for it), when it has a parent; None otherwise."""
    current = reply
    while current is not None and not _ends_on_question(current):
        parent = current.parent_config
        current = states.get(parent["configurable"]["checkpoint_id"]) if parent else None
    while current is not None and current.parent_config:
        parent = states.get(current.parent_config["configurable"]["checkpoint_id"])
        if parent is None or not _ends_on_question(parent):
            return current if parent is not None else None
        current = parent
    return None


async def _latest_below(graph_app, thread_id: str, checkpoint_id: str) -> str:
    """The thread head if it descends from ``checkpoint_id``, else the
    checkpoint itself: a second turn "after the debate" follows the first
    instead of branching beside it."""
    head, _ = await fork_point(graph_app, thread_id, None)
    states = await thread_state_map(graph_app, thread_id)
    current = states.get(head)
    while current is not None:
        if current.config["configurable"]["checkpoint_id"] == checkpoint_id:
            return node_checkpoint(states[head], states)
        parent = current.parent_config
        current = states.get(parent["configurable"]["checkpoint_id"]) if parent else None
    return checkpoint_id


# ─── Arena ───────────────────────────────────────────────────────


def model_contexts(models: Sequence[str], context: ContextSettings,
                   angles: Optional[Mapping[str, str]] = None) -> Dict[str, ContextSettings]:
    """Each model's settings for a turn: the turn's, with that model's angle.
    ValueError for an angle given to a model that isn't answering, or one the
    settings refuse (ContextSettings.problem)."""
    angles = {m: a for m, a in (angles or {}).items() if a and a.strip()}
    if stray := [m for m in angles if m not in models]:
        raise ValueError(f"An angle was given for {', '.join(stray)}, which isn't answering this turn.")
    contexts = {m: context.with_angle(angles[m]) if m in angles else context for m in models}
    for c in contexts.values():
        if c.angle and (problem := c.problem()):
            raise ValueError(problem)
    return contexts


async def run_arena(
    graph_app,
    prompt: str,
    thread_id: str,
    models: Optional[List[str]] = None,
    toggles: Optional[Dict[str, Any]] = None,
    synthesizer: Optional[str] = None,
    timeout: Optional[float] = None,
    context: ContextSettings = DEFAULT_CONTEXT,
    *,
    parent_checkpoint_id: Optional[str] = None,
    after_debate: Optional[str] = None,
    documents: Optional[Mapping[str, str]] = None,
    document_names: Optional[Sequence[str]] = None,
    is_deliberation: bool = False,
    join_turn: Optional[str] = None,
    angles: Optional[Mapping[str, str]] = None,
    author: Optional[str] = None,
    late: Optional[LateAnswers] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Ask every model the same question in parallel, then optionally synthesize.

    Events:
      start            {models, thread_id, parent_checkpoint_id, parents, new_thread, turn_id, prompt,
                        warnings (panel_warnings)}
      token            {model, token}
      end              {model, content, checkpoint_id, error, attached_documents, retrieved, notices, metrics};
                       a model past the time limit whose call was kept (``late``) also has
                       ``still_answering: True``: its reply will land in this turn
      synthesis_start  {model, legend}
      synthesis_token  {model, token}
      synthesis        {model, content, checkpoint_id, error, metrics, legend}

    ``legend`` says who wrote each lettered answer the synthesizer read
    ([{label: "Answer A", model, model_name, checkpoint_id}]): it reads them
    as "Answer A", "Answer B", … (blind_labels), never by model.

    ``metrics`` is the reply's time, tokens and cost (services/metrics.py);
    None for a model that failed.

    Where each model forks is turn_start(): ``parent_checkpoint_id``, the
    debate ``after_debate``, or each model's own latest reply.
    ``is_deliberation`` makes it a Deliberation turn: each model critically
    reviews the conversation, so it needs one. The synthesis is a separate,
    explicit model call over the answers, hung from the question they
    answered; it runs only when ``synthesizer`` is set and at least two
    models answered.

    ``join_turn`` (a turn id, or one of its replies' checkpoints) adds
    ``models`` to a turn the thread already has instead (join_point): they
    answer its question, from where it was asked, as more answers of that
    turn; the turn's other models are not asked again. It takes no prompt,
    debate, Deliberation (the turn's own applies) or synthesis.

    ``angles`` gives models their own angle ({model: angle}, e.g. one
    reviews a plan's security, another its cost): the question is the same
    for every model, the angle goes with its system prompt and stays on its
    reply. Only models of this turn may have one; the synthesis gets none.

    A model still answering when ``timeout`` runs out is reported as timed
    out; with ``late`` (a process that outlives the call: the MCP server)
    its call is kept running there and its reply lands in this turn later,
    rather than being cancelled and paid for anyway.

    ``author`` is the model that wrote what the answers review (a plan, a
    draft, code), as the caller names it: it is left out of the default
    models (resolve_panel), warned about when it or its provider reviews
    (panel_warnings), and recorded on the turn (runs.AUTHOR_KEY), so a later
    synthesis of these answers keeps its provider out too.
    """
    angles = {m: a for m, a in (angles or {}).items() if a and a.strip()}
    if join_turn:
        if prompt and prompt.strip():
            raise ValueError("Adding a model to a turn asks the turn's own question; pass no prompt.")
        if after_debate or is_deliberation or synthesizer:
            raise ValueError("Adding a model to a turn takes no debate, Deliberation or synthesis.")
        if not models:
            raise ValueError("Name the model(s) to add to the turn.")
    else:
        check_message(prompt)
    check_documents(documents)
    requested = list(models or [])
    models = resolve_panel(models, author)
    if synthesizer:
        resolve_models([synthesizer])
    contexts = model_contexts(models, context, angles)

    joins = False
    if join_turn:
        points = [await join_point(graph_app, thread_id, join_turn, m, parent_checkpoint_id) for m in models]
        first = points[0]
        prompt, is_deliberation, joins = first.message, first.is_deliberation, True
        if not documents and document_names is None:
            document_names = first.document_names
        turn_id = first.turn_id
        parents = {m: p.parent for m, p in zip(models, points)}
        start = TurnStart(first.parent, parents)
    else:
        start = await turn_start(graph_app, thread_id, parent_checkpoint_id, after_debate)
        if is_deliberation and start.new_thread:
            raise ValueError("Deliberation reviews a conversation; this thread has none yet.")
        turn_id = new_turn_id()
        parents = {m: start.parent_for(m) for m in models}
    yield {
        "type": "start", "models": models, "thread_id": thread_id, "parent_checkpoint_id": start.default,
        "parents": parents, "new_thread": start.new_thread, "turn_id": turn_id, "prompt": prompt,
        "warnings": panel_warnings(requested, models, synthesizer, author),
    }

    queue: asyncio.Queue = asyncio.Queue()

    async def _produce(model: str):
        try:
            async for event in model_turn(graph_app, thread_id, parents[model], model, prompt, toggles, contexts[model],
                                          documents=documents, document_names=document_names,
                                          is_deliberation=is_deliberation, turn_id=turn_id, joins_turn=joins,
                                          configurable={AUTHOR_KEY: author} if author else None):
                await queue.put(event)
                if event["type"] == "end":
                    # Also the task's result: a kept late call reports it (LateAnswers.settle).
                    return event
        except Exception as e:
            event = {"type": "end", "model": model, "content": "", "checkpoint_id": None, "error": str(e)}
            await queue.put(event)
            return event

    tasks = [asyncio.create_task(_produce(m)) for m in models]
    answers: Dict[str, Dict[str, Any]] = {}
    loop = asyncio.get_running_loop()
    started = loop.time()
    if timeout is None:
        timeout = ARENA_TIMEOUT_SECONDS * timeout_factor(context.reasoning_effort)
    deadline = loop.time() + timeout
    timed_out = False
    try:
        while len(answers) < len(models):
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                break
            try:
                event = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                timed_out = True
                break
            if event["type"] == "end":
                answers[event["model"]] = event
            yield event
    finally:
        pending = [t for t in tasks if not t.done()]
        # Out of time, not stopped: let them finish into the turn, within
        # the late limit (a time limit already past it keeps nothing).
        keeping = timed_out and late is not None and late.left(started) > 0
        if keeping:
            late.keep({m: t for m, t in zip(models, tasks) if not t.done()}, started)
        else:
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    for model in models:
        if model not in answers:
            error = f"timed out after {timeout:.0f}s"
            if keeping:
                error += ("; it is still answering, and its reply will be added to this turn (with its cost) when it "
                          f"arrives, unless it is still answering {late.limit_seconds / 60:.0f} minutes after the turn started")
            event = {"type": "end", "model": model, "content": "", "checkpoint_id": None, "error": error,
                     **({"still_answering": True} if keeping else {})}
            answers[model] = event
            yield event

    usable = [answers[m] for m in models if not answers[m]["error"] and answers[m]["content"]]
    if not synthesizer or len(usable) < 2:
        return

    asked = await question_point(graph_app, thread_id, usable[0]["checkpoint_id"])
    ask = synthesis_ask([{**a, "question": prompt, "turn_id": turn_id, "author": author} for a in usable])
    async for event in _synthesize(graph_app, thread_id, asked, synthesizer, ask, toggles, context):
        yield event


async def _synthesize(graph_app, thread_id, parent, synthesizer, ask: "SynthesisAsk", toggles,
                      context=DEFAULT_CONTEXT):
    yield {"type": "synthesis_start", "model": synthesizer, "legend": ask.legend}
    try:
        async for event in model_turn(graph_app, thread_id, parent, synthesizer, ask.prompt, toggles, context,
                                      turn_kind=SYNTHESIS_TURN, turn_note=ask.note):
            if event["type"] == "token":
                yield {"type": "synthesis_token", "model": synthesizer, "token": event["token"]}
            else:
                yield {**event, "type": "synthesis", "legend": ask.legend}
    except Exception as e:
        error = (f"{e} The answers are kept: synthesize them again (synthesize_answers, crucible synthesize), "
                 "with another synthesizer if this one keeps failing.")
        yield {"type": "synthesis", "model": synthesizer, "content": "", "checkpoint_id": None, "error": error,
               "legend": ask.legend}


async def collect(events: AsyncGenerator[Dict[str, Any], None]) -> Dict[str, Any]:
    """Drain a run_arena / synthesize_thread stream into one JSON-able result."""
    result: Dict[str, Any] = {"thread_id": None, "answers": {}, "synthesis": None, "warnings": []}
    async for event in events:
        if event["type"] == "start":
            result["thread_id"] = event["thread_id"]
            result["parent_checkpoint_id"] = event["parent_checkpoint_id"]
            result["warnings"] = event.get("warnings") or []
        elif event["type"] == "end":
            result["answers"][event["model"]] = {k: event.get(k) for k in ("content", "checkpoint_id", "error", "metrics", "angle", "effort", "incomplete", "notices")}
        elif event["type"] == "synthesis":
            result["synthesis"] = {k: event.get(k) for k in ("model", "content", "checkpoint_id", "error", "metrics", "incomplete", "legend")}
    return result


# ─── Synthesize existing answers ─────────────────────────────────


async def latest_branch_answers(graph_app, thread_id: str) -> List[Dict[str, Any]]:
    """The final AI reply on every branch tip of a thread, oldest first.

    For an arena turn that is each model's answer; for a branched chat it is
    where each line of the conversation ended up.
    """
    from app.services.tree import load_thread_states

    states = await load_thread_states(graph_app, thread_id)
    parents = {
        s.parent_config["configurable"]["checkpoint_id"]
        for s in states
        if s.parent_config
    }
    answers: List[Dict[str, Any]] = []
    seen: set = set()
    for s in sorted(states, key=lambda s: s.created_at or ""):
        cid = s.config["configurable"]["checkpoint_id"]
        if cid in parents or s.next:
            continue
        last_ai = next(
            (m for m in reversed(s.values.get("messages", [])) if getattr(m, "type", "") == "ai"),
            None,
        )
        if last_ai is None:
            continue
        content = extract_text(last_ai.content)
        if not content or content in seen:
            continue
        seen.add(content)
        answers.append({
            "model": getattr(last_ai, "name", None) or s.values.get("active_peer") or "model",
            "content": content,
            "checkpoint_id": cid,
            "metrics": message_metrics(last_ai, day=snapshot_day(s)),
            "angle": reply_angle(last_ai),
            "effort": reply_effort(last_ai),
            "incomplete": reply_incomplete(last_ai),
        })
    return answers


async def answer_at(graph_app, thread_id: str, checkpoint_id: str) -> Dict[str, Any]:
    """The reply a checkpoint ends on and the question it answered:
    {model, content, checkpoint_id, question, metrics, angle, effort,
    incomplete, turn_id, author (what the turn's answers review was written by, when
    the caller said)}. Raises ValueError if there is none."""
    state = await graph_app.aget_state(thread_config(thread_id, checkpoint_id))
    messages = (state.values or {}).get("messages", []) if state else []
    if not messages or getattr(messages[-1], "type", "") != "ai":
        raise ValueError(f"Checkpoint {checkpoint_id} on thread {thread_id} is not a reply.")
    last = messages[-1]
    question = next((extract_text(m.content) for m in reversed(messages) if getattr(m, "type", "") == "human"), "")
    return {
        "model": getattr(last, "name", None) or state.values.get("active_peer") or "model",
        "content": extract_text(last.content),
        "checkpoint_id": checkpoint_id,
        "question": question,
        "metrics": message_metrics(last, day=snapshot_day(state)),
        "angle": reply_angle(last),
        "effort": reply_effort(last),
        "incomplete": reply_incomplete(last),
        "turn_id": (state.metadata or {}).get(TURN_ID_KEY),
        "author": (state.metadata or {}).get(AUTHOR_KEY),
    }


def _ends_on_question(state) -> bool:
    messages = (state.values or {}).get("messages", []) if state else []
    return bool(messages) and getattr(messages[-1], "type", "") == "human"


async def question_point(graph_app, thread_id: str, answer_checkpoint_id: str) -> str:
    """The checkpoint where the question a reply answers was asked: the
    tree's node for that question, which a synthesis of its answers hangs
    from, as in the web UI. The reply's own checkpoint if no question
    precedes it."""
    state = await graph_app.aget_state(thread_config(thread_id, answer_checkpoint_id))
    while state is not None and not _ends_on_question(state) and state.parent_config:
        state = await graph_app.aget_state(state.parent_config)
    if not _ends_on_question(state):
        return answer_checkpoint_id
    # The run writes several checkpoints ending on the question; the first is
    # the tree's node.
    while state.parent_config:
        parent = await graph_app.aget_state(state.parent_config)
        if not _ends_on_question(parent):
            break
        state = parent
    return state.config["configurable"]["checkpoint_id"]


ANSWER_LABEL = "Answer {letter}"
_LABEL_LETTER = re.compile(r"^answer\s+([a-z])$", re.I)


@dataclass(frozen=True)
class Labelled:
    """Answers as a synthesizer reads them: the question line, (label,
    content) pairs in the order shown, the answers in that order, and their
    letters ("A", "B", …), empty when they are shown by model name."""

    question: str
    pairs: List[Tuple[str, str]]
    answers: List[Mapping[str, Any]]
    letters: List[str] = field(default_factory=list)

    @property
    def legend(self) -> List[Dict[str, Any]]:
        """Who wrote each lettered answer, for the reader (empty when named)."""
        return [
            {"label": ANSWER_LABEL.format(letter=letter), "model": a["model"],
             "model_name": display_name(a["model"]), "checkpoint_id": a.get("checkpoint_id")}
            for letter, a in zip(self.letters, self.answers)
        ]

    def model_of(self, label: str) -> Optional[str]:
        """The model behind a label as a model wrote it back ("Answer B",
        "answer b"), or None for anything else ("all answers")."""
        m = _LABEL_LETTER.match(re.sub(r"\([^)]*\)", "", label).strip(" .*[]"))
        if not m or m.group(1).upper() not in self.letters:
            return None
        return self.answers[self.letters.index(m.group(1).upper())]["model"]


def _question_line(answers: Sequence[Mapping[str, Any]]) -> Tuple[str, bool]:
    questions = list(dict.fromkeys((a.get("question") or "").strip() for a in answers))
    if len(questions) == 1:
        return questions[0] or "(see the answers below)", False
    return "(several questions: each answer is shown with the one it answered)", True


_LEFT_OUT = {"cut_off": "cut off before its end", "no_answer": "its author gave no answer"}


def _with_context(labels: Sequence[str], answers: Sequence[Mapping[str, Any]], several: bool) -> List[str]:
    # An answer written from an angle the person gave says so, so the
    # synthesizer (an issue list above all) can say which angle saw what.
    labels = [f"{label} (asked to answer from this angle: {a['angle']})" if a.get("angle") else label
              for label, a in zip(labels, answers)]
    # Nor is one that stops mid-sentence read as all its author had to say.
    labels = [f"{label} ({_LEFT_OUT[a['incomplete']['kind']]})" if a.get("incomplete") else label
              for label, a in zip(labels, answers)]
    if several:
        labels = [f"{label}, answering: {a.get('question') or '(no question)'}" for label, a in zip(labels, answers)]
    return labels


def named_labels(answers: Sequence[Mapping[str, Any]], turn_models: Optional[Sequence[str]] = None) -> Labelled:
    """Answers labelled by model, in the order given: for a reader's own
    question about them, which may name a model. A model that appears
    twice is numbered."""
    line, several = _question_line(answers)
    names = [display_name(a["model"]) for a in answers]
    labels = [f"{n} #{names[:i + 1].count(n)}" if names.count(n) > 1 else n for i, n in enumerate(names)]
    labels = _with_context(labels, answers, several)
    return Labelled(line, list(zip(labels, (a["content"] for a in answers))), list(answers))


def blind_labels(answers: Sequence[Mapping[str, Any]], turn_models: Optional[Sequence[str]] = None) -> Labelled:
    """Answers labelled "Answer A", "Answer B", …, never by model: a
    combiner that knows who wrote what tends to defer to the names it rates
    (and to its own). One turn's answers take the letters a blind
    comparison gives them (votes.blind_order over ``turn_models``, every
    model that answered the turn, so two answers picked from three keep
    their cards' letters: "Answer A" in the synthesis is the card marked A);
    answers from several turns are lettered in the order given. Shown in
    letter order."""
    from app.services.votes import blind_order

    turns = {a.get("turn_id") for a in answers}
    models = [a["model"] for a in answers]
    ordered = list(answers)
    letters = [chr(ord("A") + i) for i in range(len(ordered))]
    if len(turns) == 1 and None not in turns and len(set(models)) == len(models):
        order = blind_order(next(iter(turns)), [*(turn_models or ()), *models])
        ordered.sort(key=lambda a: order.index(a["model"]))
        letters = [chr(ord("A") + order.index(a["model"])) for a in ordered]
    line, several = _question_line(ordered)
    labels = _with_context([ANSWER_LABEL.format(letter=x) for x in letters], ordered, several)
    return Labelled(line, list(zip(labels, (a["content"] for a in ordered))), ordered, letters)


# How each synthesis mode shows the answers to the synthesizer: by letter,
# except a reader's own question, which may be about a model by name.
Labeller = Callable[[Sequence[Mapping[str, Any]], Optional[Sequence[str]]], Labelled]
_LABELLERS: Dict[str, Labeller] = {"ask": named_labels}


def labeller_for(mode: str) -> Labeller:
    return _LABELLERS.get(mode, blind_labels)


def synthesis_note(mode: str = "merge", question: Optional[str] = None,
                   labelled: Optional[Labelled] = None) -> Dict[str, str]:
    """What a synthesis turn records about how it was asked for
    (runs.SYNTHESIS_MODE_KEY), the replies it was written from, in the order
    shown, and, when they were lettered, which model each letter stands for
    ("A=model,B=model"). Strings, so they reach checkpoint metadata."""
    note = {SYNTHESIS_MODE_KEY: mode}
    if mode == "ask" and question:
        note[SYNTHESIS_QUESTION_KEY] = question.strip()
    if labelled is not None:
        ids = [a.get("checkpoint_id") for a in labelled.answers]
        if all(ids):
            note[SYNTHESIS_ANSWERS_KEY] = ",".join(ids)
        if labelled.letters:
            note[SYNTHESIS_LABELS_KEY] = ",".join(f"{x}={a['model']}" for x, a in zip(labelled.letters, labelled.answers))
    return note


def author_of(answers: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """The author every one of these answers was asked to review, when they
    share one (runs.AUTHOR_KEY)."""
    authors = {a.get("author") for a in answers}
    return next(iter(authors)) if len(authors) == 1 else None


def _avoiding(author: Optional[str]) -> List[str]:
    family = family_of(author)
    return [family] if family else []


async def turn_models_of(graph_app, thread_id: str, answers: Sequence[Mapping[str, Any]]) -> Optional[List[str]]:
    """Every model that answered the turn these answers belong to, when
    they belong to one: the set a blind comparison letters."""
    turns = {a.get("turn_id") for a in answers}
    if len(turns) != 1 or None in turns:
        return None
    from app.services.votes import turn_answers

    try:
        return [a["model"] for a in (await turn_answers(graph_app, thread_id, next(iter(turns))))["answers"]]
    except ValueError:
        return None


@dataclass(frozen=True)
class SynthesisAsk:
    """A synthesis request: the prompt, what the turn records about it, and
    who wrote each lettered answer."""

    prompt: str
    note: Dict[str, str]
    legend: List[Dict[str, Any]]


def synthesis_ask(answers: Sequence[Mapping[str, Any]], mode: str = "merge", *,
                  keep: Sequence[str] = (), question: Optional[str] = None,
                  turn_models: Optional[Sequence[str]] = None) -> SynthesisAsk:
    """The one place a synthesis prompt and its record are written together
    (so the letters in the prompt and the legend can't drift apart).
    ``turn_models``: every model that answered the answers' turn (blind_labels)."""
    framing = synthesis_framing(mode, keep=keep, question=question)
    labelled = labeller_for(mode)(answers, turn_models)
    return SynthesisAsk(
        build_synthesis_prompt(labelled.question, labelled.pairs, framing),
        synthesis_note(mode, question, labelled),
        labelled.legend,
    )


async def synthesis_request(
    graph_app,
    thread_id: str,
    checkpoint_ids: Sequence[str],
    mode: str = "merge",
    *,
    keep: Sequence[str] = (),
    question: Optional[str] = None,
) -> SynthesisAsk:
    """The request asking a model to synthesize the replies at
    ``checkpoint_ids``: merge them (answers written independently, as an
    arena turn's are), compare them, merge the components the reader kept
    (``keep``), or answer the reader's ``question`` about them (``mode``,
    synthesis.SYNTHESIS_MODES). ValueError for fewer than two answers, an
    unknown mode, or a mode missing what it needs."""
    answers = [await answer_at(graph_app, thread_id, cid) for cid in dict.fromkeys(checkpoint_ids)]
    if len(answers) < 2:
        raise ValueError(f"Synthesis needs at least two answers; got {len(answers)}.")
    return synthesis_ask(answers, mode, keep=keep, question=question,
                         turn_models=await turn_models_of(graph_app, thread_id, answers))


async def answer_components(
    graph_app,
    thread_id: str,
    checkpoint_ids: Optional[Sequence[str]] = None,
    model: Optional[str] = None,
    *,
    factory=None,
) -> Dict[str, Any]:
    """The checklist to choose from before a "checklist" synthesis: the
    answers at ``checkpoint_ids`` (default: the answers to the latest
    question) split into components, each naming the answers that contain
    it. A helper call, not a turn: nothing is written to the thread.
    ``model`` writes the list (default: referee.default_synthesizer, from a
    provider that wrote none of them); it reads the answers by letter, and
    each component's ``sources`` are given back as model names;
    ValueError if it lists none."""
    from langchain_core.messages import HumanMessage

    from app.llm import model_factory_from
    from app.services.recall import INTERNAL_TAG

    if checkpoint_ids:
        answers = [await answer_at(graph_app, thread_id, cid) for cid in dict.fromkeys(checkpoint_ids)]
    else:
        answers = await latest_turn_answers(graph_app, thread_id)
    if len(answers) < 2:
        raise ValueError(f"A checklist needs at least two answers; got {len(answers)}.")
    model = model or default_synthesizer([a["model"] for a in answers], avoid_families=_avoiding(author_of(answers)))
    resolve_models([model])
    labelled = blind_labels(answers, await turn_models_of(graph_app, thread_id, answers))
    config = {"configurable": {"model_factory": factory}} if factory else {}
    llm = model_factory_from(config).chat(model, {})
    response = await unstreamed(llm.ainvoke([HumanMessage(content=component_request(labelled.question, labelled.pairs))],
                                            config={"tags": [INTERNAL_TAG]}), model)
    components = parse_components(extract_text(response.content))

    def named(source: str) -> str:
        # The reader picks parts by who wrote them; the model saw only letters.
        model_id = labelled.model_of(source)
        return display_name(model_id) if model_id else source

    return {"thread_id": thread_id,
            "components": [{"text": c.text, "sources": [named(x) for x in c.sources]} for c in components],
            "usage": usage_summary([call_entry(response, model, "components")], day=utc_day())}


async def latest_turn_answers(graph_app, thread_id: str) -> List[Dict[str, Any]]:
    """The answers to the thread's latest question: every model's reply in
    the turn the latest answer belongs to, syntheses left out. Threads
    written before turns were tagged: the latest answer on every branch that
    isn't a synthesis."""
    from app.services.tree import is_synthesis_reply

    head, new_thread = await fork_point(graph_app, thread_id, None)
    if new_thread:
        return []
    states = await thread_state_map(graph_app, thread_id)
    replies = await _latest_turn_replies(graph_app, thread_id, head)
    if replies:
        return [await answer_at(graph_app, thread_id, cid) for cid in replies.values()]
    return [
        a for a in await latest_branch_answers(graph_app, thread_id)
        if a["checkpoint_id"] not in states or not is_synthesis_reply(states[a["checkpoint_id"]])
    ]


async def synthesize_thread(
    graph_app,
    thread_id: str,
    synthesizer: Optional[str] = None,
    toggles: Optional[Dict[str, Any]] = None,
    context: ContextSettings = DEFAULT_CONTEXT,
    *,
    checkpoint_ids: Optional[Sequence[str]] = None,
    parent_checkpoint_id: Optional[str] = None,
    mode: str = "merge",
    keep: Sequence[str] = (),
    question: Optional[str] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Synthesize answers already on a thread: exactly the replies at
    ``checkpoint_ids`` (the web UI's "Synthesize answers"), by default the
    answers to the latest question (latest_turn_answers). Written beside
    them, from the question they answer (question_point), unless
    ``parent_checkpoint_id`` says where. ``synthesizer`` defaults to a
    model from a provider that wrote none of them (referee.default_synthesizer),
    which reads them by letter (blind_labels; a reader's own question, mode
    "ask", by name). ``mode``, ``keep`` and ``question`` (the reader's,
    for mode "ask") as in synthesis_request. Raises ValueError when there is
    nothing to synthesize or the mode lacks what it needs.
    """
    synthesis_framing(mode, keep=keep, question=question)  # a mode missing what it needs fails before any read
    if checkpoint_ids:
        answers = [await answer_at(graph_app, thread_id, cid) for cid in dict.fromkeys(checkpoint_ids)]
    else:
        answers = await latest_turn_answers(graph_app, thread_id)
    if len(answers) < 2:
        raise ValueError(
            f"Synthesis needs at least two answers; {'got' if checkpoint_ids else f'thread {thread_id} has'} "
            f"{len(answers)}. Name them with their checkpoints."
        )
    answering = [a["model"] for a in answers]
    author = author_of(answers)
    synthesizer = synthesizer or default_synthesizer(answering, avoid_families=_avoiding(author))
    resolve_models([synthesizer])
    asked = answers[0].get("question") or await _latest_question(graph_app, thread_id)
    parent, _ = await fork_point(
        graph_app, thread_id,
        parent_checkpoint_id or await question_point(graph_app, thread_id, answers[0]["checkpoint_id"]),
    )
    yield {"type": "start", "models": answering, "thread_id": thread_id,
           "parent_checkpoint_id": parent, "parents": {}, "new_thread": False, "turn_id": None,
           "warnings": panel_warnings(answering, answering, synthesizer, author)}
    for a in answers:
        yield {"type": "end", "model": a["model"], "content": a["content"], "checkpoint_id": a["checkpoint_id"],
               "error": None, "metrics": a.get("metrics"), "angle": a.get("angle"), "effort": a.get("effort"),
               "incomplete": a.get("incomplete")}
    ask = synthesis_ask([{**a, "question": a.get("question") or asked} for a in answers], mode,
                        keep=keep, question=question, turn_models=await turn_models_of(graph_app, thread_id, answers))
    async for event in _synthesize(graph_app, thread_id, parent, synthesizer, ask, toggles, context):
        yield event


async def _latest_question(graph_app, thread_id: str) -> str:
    state = await graph_app.aget_state(thread_config(thread_id))
    for m in reversed(state.values.get("messages", []) if state.values else []):
        if getattr(m, "type", "") == "human":
            return extract_text(m.content)
    return "(see the answers below)"


# ─── Reading threads ─────────────────────────────────────────────


async def thread_messages(graph_app, thread_id: str, checkpoint_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """The conversation on one path (head by default), oldest first."""
    state = await graph_app.aget_state(thread_config(thread_id, checkpoint_id))
    if not state.values:
        raise ValueError(f"Thread {thread_id} not found.")
    from app.services.tree import is_synthesis_prompt

    out = []
    for m in state.values.get("messages", []):
        kind = getattr(m, "type", "")
        if kind not in ("human", "ai") or is_synthesis_prompt(m):
            continue
        out.append({
            "role": "user" if kind == "human" else "assistant",
            "model": getattr(m, "name", None) if kind == "ai" else None,
            "content": extract_text(m.content),
        })
    return out
