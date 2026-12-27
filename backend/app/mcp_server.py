"""MCP server: The Crucible as a tool for external agents.

Everything the web UI does to a conversation is a tool here (the parity
table in tests/test_parity.py keeps it that way), except writing API keys:
a key passed through a tool call goes through the calling model's context.

Shapes are shared across tools: an answer is always {model, model_name,
content, checkpoint_id, error, metrics}; debate rounds are always a list of
{round, question, responses, errors, ...}; every checkpoint id is the tree
node's (get_thread_tree), so any id from any tool works with any other.

Tools return structured data (dicts) and raise ToolError on failure, so an
agent sees an error result instead of a successful call whose text happens to
start with "Error:". Each description states what the tool returns before
its arguments: FastMCP turns an ``Args:`` section into the parameters'
descriptions and drops the rest of the docstring after it.

Run with:  uv run python -m app.mcp_server   (stdio transport)
"""

import asyncio
import functools
import inspect
import logging
import os
import sys
import threading
from contextlib import asynccontextmanager, contextmanager

import anyio
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4

from fastmcp import FastMCP
from mcp import types as mcp_types
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware

from app.core import database as db
from app.core.database import ThreadDocumentStore
from app.core.schema import is_summary_message, summary_text
from app.mcp_tasks import JobTasks
from app.registry import display_name, family_of
from app.services import arena as arena_svc
from app.services.drain import METHOD as DRAIN_METHOD, Drain
from app.services.caller import SESSION_META, current_caller_source, reset_caller_session, set_caller_session
from app.services.jobs import Jobs, in_job
from app.services.referee import default_synthesizer
from app.services import debate as debate_svc
from app.services import history
from app.services import threads as threads_svc
from app.services.context import ContextSettings
from app.services.message_format import incomplete_warning
from app.services.uploads import read_documents
from app.utils.helpers import extract_text

@asynccontextmanager
async def _lifespan(_server):
    """The server's jobs end with it: cancel what still runs, letting each
    settle what it stored (a debate is left interrupted)."""
    try:
        yield {}
    finally:
        logging.getLogger(__name__).info("[MCP] shutting down; stopping this server's running jobs")
        # Shutdown runs inside a cancelled scope: shielded, the jobs get to
        # settle what they stored instead of being cut off mid-cleanup.
        with anyio.CancelScope(shield=True):
            await JOBS.close()
            await LATE.close()




class CallerSession(Middleware):
    """Each tool call runs as the session its request names, jobs, tasks and
    late answers it starts included: they inherit its context. Read per call,
    since one server outlives a session's /clear."""

    async def on_call_tool(self, context, call_next):
        request = context.fastmcp_context.request_context if context.fastmcp_context else None
        token = set_caller_session((request.meta or {}).get(SESSION_META) if request else None)
        try:
            return await call_next(context)
        finally:
            reset_caller_session(token)


mcp = FastMCP("The Crucible", lifespan=_lifespan, middleware=[CallerSession()])


# Tool calls running now: a server draining for a new version waits for them.
_IN_FLIGHT = [0]
_IN_FLIGHT_LOCK = threading.Lock()


@contextmanager
def _in_flight():
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT[0] += 1
    try:
        yield
    finally:
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT[0] -= 1


# backend/.env, kept in step with the file (core/keyfile.py): set by the
# entry point when there is one; None as a service (keys from the
# environment) and in tests.
KEYS: Optional[Any] = None


def _refresh_keys() -> None:
    if KEYS is not None:
        KEYS.refresh()


def _quiet(fn):
    """Keep any stray print() off stdout, which is the stdio transport, and
    count the call while it runs. The keys are brought up to date first, so
    what a tool reports (a key available or not) is what .env holds now."""
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            _refresh_keys()
            with _in_flight(), arena_svc.stdout_to_stderr():
                return await fn(*args, **kwargs)
    else:

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            _refresh_keys()
            with _in_flight(), arena_svc.stdout_to_stderr():
                return fn(*args, **kwargs)

    return wrapper


def _tool_error(e: Exception) -> ToolError:
    return ToolError(str(e) or e.__class__.__name__)


def _context(system_prompt: Optional[str] = None, summarizer: Optional[str] = None,
             reasoning_effort: Optional[str] = None) -> ContextSettings:
    context = ContextSettings.from_frame(
        {"system_prompt": system_prompt, "summarizer": summarizer, "reasoning_effort": reasoning_effort}
    )
    if problem := context.problem():
        raise ToolError(problem)
    return context


def _debate_context(session_id: str, system_prompt: Optional[str], summarizer: Optional[str],
                    reasoning_effort: Optional[str]) -> Optional[ContextSettings]:
    """The debate's stored settings with the ones the call names over them;
    None (the stored ones as they are) when it names none."""
    context = debate_svc.stored_context(
        session_id, system_prompt=system_prompt, summarizer=summarizer, reasoning_effort=reasoning_effort
    )
    if context is not None and (problem := context.problem()):
        raise ToolError(problem)
    return context


def _attachments(paths: Optional[List[str]]) -> Dict[str, str]:
    try:
        return read_documents(paths)
    except ValueError as e:
        raise _tool_error(e)


def _toggles(use_web_search: bool, use_rag: bool) -> Dict[str, bool]:
    return {"use_web_search": use_web_search, "use_rag": use_rag}


def _maybe_toggles(session: Dict[str, Any], use_web_search: Optional[bool], use_rag: Optional[bool]):
    """The debate's start toggles with the ones the call names; None (the
    stored ones) when it names none."""
    if use_web_search is None and use_rag is None:
        return None
    toggles = dict((session.get("settings") or {}).get("toggles") or {})
    if use_web_search is not None:
        toggles["use_web_search"] = use_web_search
    if use_rag is not None:
        toggles["use_rag"] = use_rag
    return toggles


def _synthesis(event: Dict[str, Any]) -> Dict[str, Any]:
    """A synthesis: an answer plus who wrote each lettered answer it read."""
    return {**_answer(event), "legend": event.get("legend") or None}


def _answer(event: Dict[str, Any]) -> Dict[str, Any]:
    """One answer, the same shape in every tool."""
    return {
        "model": event.get("model"),
        "model_name": display_name(event.get("model")),
        "content": event.get("content") or "",
        "checkpoint_id": event.get("checkpoint_id"),
        "error": event.get("error"),
        # Time, tokens and cost of the reply (services/metrics.py); None when
        # the reply recorded none (a failure, a reply from before metrics).
        "metrics": event.get("metrics"),
        # The angle the model was asked to answer from (invoke_arena's
        # `angles`); None for none.
        "angle": event.get("angle"),
        # The reasoning effort it answered at ({choice, level}); None at the
        # model's default (invoke_arena's `reasoning_effort`).
        "effort": event.get("effort"),
        # {kind: cut_off | no_answer, message}; None for a whole answer.
        "incomplete": event.get("incomplete"),
    }


def _warn_incomplete(result: Dict[str, Any], event: Dict[str, Any]) -> None:
    """Say in the result's warnings what an answer lacks, or that there is none."""
    if event.get("error"):
        result["warnings"].append(f"{display_name(event['model'])} gave no answer: the call failed, which says nothing "
                                  f"about what the model would answer ({event['error']})")
    elif warning := incomplete_warning(event):
        result["warnings"].append(warning)


async def _require_thread(thread_id: str) -> None:
    if not await asyncio.to_thread(db.thread_exists, thread_id):
        raise ToolError(f"Thread {thread_id} not found; omit thread_id to start a new thread (list_threads lists them).")


# ─── Models ──────────────────────────────────────────────────────


@mcp.tool()
@_quiet
def list_models(include_legacy: bool = False) -> Dict[str, Any]:
    """The model ids the other tools take: {models: [{id, name, family,
    legacy, key_available, native_search, context_window, price_per_mtok:
    {input, output, cached_input} | null, reasoning_efforts, tier,
    positioning, recommended_reviewer, note}]}. `note`, when set, is what
    using the model here showed (read it before choosing an effort). Only models with
    key_available=true can be called; native_search says which can use
    use_web_search; prices are USD per million tokens today. Never assume a
    model is cheap from its name.

    To pick reviewers: `tier` is how the model's own provider ranks it on its
    models page (top, high, mid, fast; null where the page says nothing),
    `positioning` the provider's words {says, source, checked}, and
    `recommended_reviewer` marks the one model per provider to suggest (its
    "top"). Reviewers from providers other than the author's make errors
    less correlated with it (invoke_arena `author`)."""
    models = [m for m in arena_svc.list_models() if include_legacy or not m["legacy"]]
    return {"models": models}


# ─── Turns ───────────────────────────────────────────────────────


def _arena_timeout() -> Optional[float]:
    """An arena turn's time limit: the long one when nobody waits on the call
    (a job or an MCP task here, or a platform in front of this server that
    keeps a long call going in the background), else the default."""
    if in_job() or current_caller_source() == "platform":
        return arena_svc.BACKGROUND_ARENA_TIMEOUT_SECONDS
    return None


@mcp.tool()
@_quiet
async def invoke_arena(
    prompt: str = "",
    models: Optional[List[str]] = None,
    thread_id: Optional[str] = None,
    parent_checkpoint_id: Optional[str] = None,
    after_debate_session_id: Optional[str] = None,
    deliberation: bool = False,
    synthesize: bool = True,
    synthesizer: Optional[str] = None,
    attachments: Optional[List[str]] = None,
    use_rag: bool = False,
    use_web_search: bool = False,
    system_prompt: Optional[str] = None,
    summarizer: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    join_turn: Optional[str] = None,
    angles: Optional[Dict[str, str]] = None,
    author: Optional[str] = None,
) -> Dict[str, Any]:
    """Ask one or more models the same message in parallel: a chat turn (one
    model, synthesize=false), an arena turn, or a Deliberation; or, with
    join_turn, add models to a turn already answered.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {thread_id, new_thread, turn_id, answers: [{model, model_name,
    content, checkpoint_id, error, metrics, angle, parent_checkpoint_id,
    attached_documents, retrieved, notices}], synthesis: answer + legend |
    null, synthesis_skipped?, warnings}. Each answer's checkpoint_id is where to continue
    that model from. `metrics` is {ttft_ms, total_ms, input_tokens,
    output_tokens, reasoning_tokens, cached_input_tokens, cost_usd, helpers}
    (times, tokens and cost of the answering call; reasoning and cached
    tokens are part of output and input; cost_usd null = the model has no
    known price), or null. `helpers` is the other calls made for that answer
    (a history summary, document grading, recall): {calls, kinds,
    input_tokens, output_tokens, reasoning_tokens, cached_input_tokens,
    cost_usd, unpriced}, or null.
    Some models take 10 to 30 minutes on a long review. Each has 45
    minutes when the call runs in the background; when a client waits on it,
    5 (15 at medium effort or above). A model past that is reported as timed out
    but keeps running, and its reply is added to the turn (with its cost)
    when it arrives, up to an hour after the turn started: read it with
    get_thread_messages before asking again, which would be billed twice.
    `notices` say what degraded a turn without failing it (a summary that
    couldn't be written, document search that failed). Raises if every
    model failed; a new thread whose first turn failed entirely is removed,
    unless a model is still answering into it: the error then names the
    thread, where its reply will land.
    `warnings` say what weakens the answers as independent evidence: default
    models left out for want of a key, every answer from one provider, a
    synthesizer that also answered; which models' calls failed, and which answers are incomplete. An
    answer's `incomplete` is null for a whole one, else {kind, message}:
    "cut_off" (it reached its output limit, so the end is missing) or
    "no_answer" (it spent the limit reasoning and wrote nothing, with no
    error). Both are billed; a lower reasoning_effort leaves more room.

    The synthesizer reads the answers as "Answer A", "Answer B", … , never
    by model, and its text refers to them so; `legend` is [{label, model,
    model_name, checkpoint_id}], who each letter is.

    Where each model starts: parent_checkpoint_id if given; else
    after_debate_session_id; else each model continues its own latest reply
    on the thread (models that answered side by side keep separate
    conversations) and a model with none continues the latest answer.

    Angles: to review a plan or an idea from several sides, give each model
    its own (angles={"gpt-6.2-astra": "security", "claude-opus-5-6": "the
    case against it"}); the question stays the same for all, and each answer
    says its angle. synthesize_answers(mode="issues") then lists every
    problem raised, with who raised it.

    Files: attachments are local paths whose text is in this turn only;
    upload_document indexes a file for use_rag on every later turn.

    Adding to a turn (join_turn): the models answer that turn's own question
    from where it was asked (on the branch of the reply named, else of the
    turn's first reply), with its Deliberation and attached files, and get
    its turn_id; its other models are not asked again. Takes no prompt,
    deliberation, attachments or debate, and writes no synthesis
    (synthesize_answers combines the whole turn). Refused for a model that
    already answered the turn.

    Args:
        prompt: The message (optional with deliberation).
        models: Model IDs (list_models). Default: the standard arena trio, limited to models with keys.
        thread_id: An existing thread to continue; omit it to start a new thread.
        parent_checkpoint_id: Branch from this checkpoint (get_thread_tree). To edit a message, branch from the checkpoint before it with the new text; branching from a message itself adds yours to it.
        after_debate_session_id: Continue the debate's thread after it: its rounds and synthesis become context (the first time it is written down; later calls continue after the newest turn).
        deliberation: Each model critically reviews the conversation so far instead of answering a new question; needs a thread with history; no synthesis.
        synthesize: Add a synthesis of the answers (needs two that succeeded).
        synthesizer: Model that writes the synthesis. Default: a model from a provider that didn't answer, when one has a key (else the first model, with a warning).
        attachments: Local file paths (.pdf .txt .md .csv, 10 MB each) in this turn's context, at most 400,000 characters of text together; more is refused, not cut.
        use_rag: Search the files uploaded to this thread (upload_document).
        use_web_search: Let models that support it (list_models native_search) search the web.
        system_prompt: Instructions sent to every model (and the synthesizer) before the conversation. Default: none.
        summarizer: Model that summarizes history once the thread outgrows a model's budget. Default: the app's.
        reasoning_effort: How hard the answering models reason: low, medium, high or max (each model's highest; list_models shows which each takes). A model without that level answers at its default, with a notice. Default: each model's default.
        join_turn: Add `models` (required) to this answered turn of thread_id: its turn_id, or one of its replies' checkpoint_id (get_thread_tree shows both).
        angles: {model id: angle} for models of this turn: what each answers from (a focus such as "security" or "the case against it", 500 characters at most). Default: none.
        author: When the answers review something a model wrote (a plan, a draft, code), that model's id (a provider's dated id or a provider name such as "anthropic" works too). It is left out of the default models, the default synthesizer comes from another provider, a later synthesize_answers of this turn does the same, and `warnings` names any reviewer or synthesizer from its provider. Named `models` are kept as given. Default: none.
    """
    if join_turn:
        if not thread_id:
            raise ToolError("join_turn needs the turn's thread_id.")
        if prompt.strip() or deliberation or attachments or after_debate_session_id:
            raise ToolError("join_turn asks the turn's own question: pass no prompt, deliberation, attachments or debate.")
        if not models:
            raise ToolError("join_turn needs the model(s) to add (models).")
    elif not prompt.strip() and not deliberation:
        raise ToolError("A prompt is required (it is optional only with deliberation).")
    if thread_id:
        await _require_thread(thread_id)
    elif after_debate_session_id:
        session = db.get_debate_session(after_debate_session_id)
        if not session:
            raise ToolError(f"Debate session {after_debate_session_id} not found.")
        thread_id = session["parent_thread_id"]
    else:
        thread_id = f"mcp-{uuid4().hex[:8]}"
    context = _context(system_prompt, summarizer, reasoning_effort)
    documents = _attachments(attachments)

    result: Dict[str, Any] = {"thread_id": thread_id, "new_thread": False, "turn_id": None, "answers": [], "synthesis": None,
                              "warnings": []}
    parents: Dict[str, str] = {}
    still_answering: List[str] = []
    try:
        resolved = arena_svc.resolve_panel(models, author)
        synthesizes = synthesize and not deliberation and not join_turn
        avoid = [f] if (f := family_of(author)) else []
        chosen_synth = (synthesizer or default_synthesizer(resolved, avoid_families=avoid)) if synthesizes else None
        async with LATE.holding(arena_svc.open_graph()) as graph_app:
            async for event in arena_svc.run_arena(
                graph_app, prompt, thread_id, models, _toggles(use_web_search, use_rag), chosen_synth,
                context=context, parent_checkpoint_id=parent_checkpoint_id, after_debate=after_debate_session_id,
                documents=documents, is_deliberation=deliberation, join_turn=join_turn, angles=angles,
                author=author, late=LATE,
                timeout=_arena_timeout(),
            ):
                if event["type"] == "start":
                    result["new_thread"], result["turn_id"] = event["new_thread"], event["turn_id"]
                    result["warnings"] = list(event.get("warnings") or [])
                    parents = event["parents"]
                elif event["type"] == "end":
                    if event.get("still_answering"):
                        still_answering.append(event["model"])
                    result["answers"].append({
                        **_answer(event), "parent_checkpoint_id": parents.get(event["model"]),
                        **{k: event.get(k) or [] for k in ("attached_documents", "retrieved", "notices")},
                    })
                    _warn_incomplete(result, event)
                elif event["type"] == "synthesis":
                    result["synthesis"] = _synthesis(event)
                    _warn_incomplete(result, event)
    except ValueError as e:
        raise _tool_error(e)

    answered = [a for a in result["answers"] if not a["error"] and a["content"]]
    if result["answers"] and not answered:
        # A new thread nothing was written to is removed; one a model is
        # still answering into, or wrote an empty reply to, is kept, with
        # what the reply cost.
        written = any(a["checkpoint_id"] for a in result["answers"])
        removed = result["new_thread"] and not still_answering and not written
        if removed:
            await asyncio.to_thread(db.delete_thread_data, thread_id)
        elif result["new_thread"]:
            from app.services.chat import name_new_thread

            await name_new_thread(thread_id, prompt, kind="deliberation" if deliberation else None)
        errors = "; ".join(f"{a['model']}: {a['error'] or (a['incomplete'] or {}).get('message')}" for a in result["answers"])
        raise ToolError(f"Every model failed{'' if removed else f' (thread {thread_id})'}: {errors}")
    if chosen_synth and len(answered) < 2:
        result["synthesis_skipped"] = f"only {len(answered)} model(s) answered; a synthesis needs two"
    if result["new_thread"]:
        from app.services.chat import name_new_thread

        await name_new_thread(thread_id, prompt, kind="deliberation" if deliberation else None)
    return result


@mcp.tool()
@_quiet
async def synthesize_answers(
    thread_id: str,
    checkpoint_ids: Optional[List[str]] = None,
    synthesizer: Optional[str] = None,
    parent_checkpoint_id: Optional[str] = None,
    system_prompt: Optional[str] = None,
    summarizer: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    mode: str = "merge",
    keep: Optional[List[str]] = None,
    question: Optional[str] = None,
) -> Dict[str, Any]:
    """Synthesize answers already on a thread, as a new reply beside them
    (under the question they answer): merge them into one, compare them in a
    table of differences, list every problem they raise (reviews), merge only the components you keep (list them with
    list_answer_components first), or answer your question about them. The
    answers may come from any branches.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {thread_id, parent_checkpoint_id, answers: [answer] (exactly the
    ones synthesized), synthesis: answer + legend, warnings}. The
    synthesizer reads the answers as "Answer A", "Answer B", … (one turn's
    answers in the letters blind comparison gives them), except with mode
    "ask", where your question may name a model; `legend` is [{label, model,
    model_name, checkpoint_id}] (null when read by name). `warnings` as in
    invoke_arena (one provider, a synthesizer that also answered).

    Args:
        thread_id: The thread.
        checkpoint_ids: The answers to synthesize (invoke_arena or get_thread_tree ids). Default: every model's answer to the thread's latest question, syntheses left out.
        synthesizer: Model that writes it. Default: a model from a provider that wrote none of the answers, when one has a key (else the first answer's model, with a warning).
        parent_checkpoint_id: Where the synthesis goes instead.
        system_prompt: Instructions sent before the conversation.
        summarizer: Model that summarizes long history.
        reasoning_effort: How hard the answering models reason: low, medium, high or max (each model's highest; list_models shows which each takes). A model without that level answers at its default, with a notice. Default: each model's default.
        mode: "merge" (one answer), "compare" (a table of where they differ), "issues" (every problem the answers raise, with who raised it: for reviews of a plan or idea), "checklist" (one answer from the `keep` components), or "ask" (answer `question` about them).
        keep: With mode "checklist": the component texts to keep, as list_answer_components returned them.
        question: With mode "ask": your question about the answers.
    """
    context = _context(system_prompt, summarizer, reasoning_effort)
    await _require_thread(thread_id)
    result: Dict[str, Any] = {"thread_id": thread_id, "parent_checkpoint_id": None, "answers": [], "synthesis": None,
                              "warnings": []}
    try:
        async with arena_svc.open_graph() as graph_app:
            async for event in arena_svc.synthesize_thread(
                graph_app, thread_id, synthesizer, context=context,
                checkpoint_ids=checkpoint_ids, parent_checkpoint_id=parent_checkpoint_id,
                mode=mode, keep=keep or (), question=question,
            ):
                if event["type"] == "start":
                    result["parent_checkpoint_id"] = event["parent_checkpoint_id"]
                    result["warnings"] = list(event.get("warnings") or [])
                elif event["type"] == "end":
                    result["answers"].append(_answer(event))
                    _warn_incomplete(result, event)
                elif event["type"] == "synthesis":
                    result["synthesis"] = _synthesis(event)
                    _warn_incomplete(result, event)
    except ValueError as e:
        raise _tool_error(e)
    if not result["synthesis"] or result["synthesis"]["error"]:
        raise ToolError(f"Synthesis failed: {(result['synthesis'] or {}).get('error')}")
    return result


@mcp.tool()
@_quiet
async def list_answer_components(
    thread_id: str,
    checkpoint_ids: Optional[List[str]] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Split answers on a thread into the components to choose from for a
    checklist synthesis: each claim, recommendation, step or caveat, merged
    where answers say the same thing. Nothing is written to the thread.
    Pass the texts you want to synthesize_answers(mode="checklist", keep=...).

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {thread_id, components: [{text, sources: [model names]}],
    usage}. The model reads the answers by letter; sources are given back
    as the models' names. `usage` is what the call cost ({calls, kinds, input_tokens,
    output_tokens, reasoning_tokens, cached_input_tokens, cost_usd,
    unpriced}), as in review_answers and check_issues.

    Args:
        thread_id: The thread.
        checkpoint_ids: The answers (invoke_arena or get_thread_tree ids). Default: every model's answer to the thread's latest question.
        model: Model that writes the list. Default: a model from a provider that wrote none of the answers, when one has a key (else the first answer's model).
    """
    await _require_thread(thread_id)
    try:
        async with arena_svc.open_graph() as graph_app:
            return await arena_svc.answer_components(graph_app, thread_id, checkpoint_ids, model)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def review_answers(thread_id: str, checkpoint_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    """Have the models that wrote a set of answers score each other's, as
    evidence beside them, never a verdict: each answer gets a letter, every
    author scores the others (never its own) from 1 to 10 with a reason,
    without model names and in its own order. Stored on the thread. One
    model call per author.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {review_key, thread_id, checkpoint_ids, question, answers: [{label,
    checkpoint_id, model, model_name, average, scores: [{reviewer,
    reviewer_name, score, reason}]}], errors: {model: message}, usage}.
    `usage` is what the reviewers' calls cost ({calls, kinds, input_tokens,
    output_tokens, reasoning_tokens, cached_input_tokens, cost_usd,
    unpriced}); null on a review stored before it was kept.

    Args:
        thread_id: The thread.
        checkpoint_ids: The answers (invoke_arena or get_thread_tree ids), by at least two different models. Default: every model's answer to the thread's latest question.
    """
    from app.services import review

    await _require_thread(thread_id)
    try:
        async with arena_svc.open_graph() as graph_app:
            return await review.review_answers(graph_app, thread_id, checkpoint_ids)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def list_answer_reviews(thread_id: str) -> Dict[str, Any]:
    """The peer reviews stored on a thread (review_answers), newest first.

    Returns {thread_id, reviews: [review]}.

    Args:
        thread_id: The thread.
    """
    from app.services import review

    await _require_thread(thread_id)
    return {"thread_id": thread_id, "reviews": review.reviews_of(thread_id)}


@mcp.tool()
@_quiet
async def check_issues(thread_id: str, checkpoint_id: str, models: Optional[List[str]] = None) -> Dict[str, Any]:
    """Check every problem of an issue list (a synthesize_answers reply with
    mode "issues") against the source the reviews answered: each checker
    reads the question and its attached documents and the problems, without
    who raised them or how many did, and says of each whether it holds,
    doesn't, or the source can't tell, with the passage it rests on. The
    verdicts are side by side, never tallied: read the ones that disagree
    yourself. A verdict marked `own` is on a problem the checker's own model
    raised. Stored on the thread. One model call per checker.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {thread_id, checkpoint_id, question, documents, source_truncated,
    checkers: [{model, model_name}], issues: [{number, problem, raised_by
    (each "Answer X" given with its model), raised_by_models, why, verdicts: [{checker, checker_name, verdict: holds|does_not_hold|cant_tell,
    reason, own}], disagree}], errors: {model: message}, usage}. `usage`
    is what the checkers' calls cost, as in review_answers.

    Args:
        thread_id: The thread.
        checkpoint_id: The issue list's checkpoint (synthesize_answers or get_thread_tree).
        models: The models that check. Default: the models that wrote the reviews.
    """
    from app.services import checks

    await _require_thread(thread_id)
    try:
        async with arena_svc.open_graph() as graph_app:
            return await checks.check_issues(graph_app, thread_id, checkpoint_id, models)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def list_issue_checks(thread_id: str) -> Dict[str, Any]:
    """The checks of issue lists stored on a thread (check_issues), newest first.

    Returns {thread_id, checks: [check]}.

    Args:
        thread_id: The thread.
    """
    from app.services import checks

    await _require_thread(thread_id)
    return {"thread_id": thread_id, "checks": checks.checks_of(thread_id)}


# ─── Debates ─────────────────────────────────────────────────────


async def _collect_debate(events, session: Dict[str, Any]) -> Dict[str, Any]:
    """A debate run's events as one result. The run records the session's
    status itself (interrupted if this call is cancelled)."""
    from contextlib import aclosing

    result: Dict[str, Any] = {
        "session_id": session["session_id"],
        "thread_id": session["parent_thread_id"],
        "labels": debate_svc.peer_legend(session),
        "rounds": [],
        "converged": None,
        "synthesis": None,
        "failed": {},
        "errors": [],
        "status": None,
        "warnings": debate_svc.role_warnings(session),
    }
    current: Optional[Dict[str, Any]] = None
    async with aclosing(events):
        async for event in events:
            kind = event["type"]
            if kind == "debate_round_start":
                current = {"round": event["round"], "responses": {}, "errors": {}, "convergence_score": None,
                           "verdict": None, "metrics": {}, "judge_usage": None}
                result["rounds"].append(current)
            elif kind == "stream_end" and current is not None:
                current["responses"][event["model"]] = event.get("content", "")
                current["metrics"][event["model"]] = event.get("metrics")
            elif kind == "error":
                if event.get("model") and current is not None:
                    current["errors"][event["model"]] = event["message"]
                    result["failed"].setdefault(event["model"], []).append(current["round"])
                else:
                    result["errors"].append(event["message"])
            elif kind == "debate_round_end" and current is not None:
                current["convergence_score"] = event.get("convergence_score")
                current["verdict"] = event.get("verdict")
                current["judge_usage"] = event.get("judge_usage")
            elif kind == "debate_converged":
                result["converged"] = {k: event.get(k) for k in ("round", "score", "reason", "method")}
            elif kind == "debate_synthesis_end":
                result["synthesis"] = _answer(event)
            elif kind == "debate_session_status":
                result["status"] = event.get("status")
    if not result["rounds"] and result["errors"]:
        raise ToolError(result["errors"][0])
    result["total"] = debate_svc.rounds_total(result["rounds"], (result["synthesis"] or {}).get("metrics"))
    return result


@mcp.tool()
@_quiet
async def run_debate(
    prompt: str,
    models: List[str],
    max_rounds: int = debate_svc.DEFAULT_ROUNDS,
    convergence_threshold: Optional[float] = None,
    mode: Literal["all", "any"] = "all",
    convergence_judge: Optional[str] = None,
    synthesizer: Optional[str] = None,
    thread_id: Optional[str] = None,
    parent_checkpoint_id: Optional[str] = None,
    peer_labels: Literal["anonymous", "named"] = "anonymous",
    attachments: Optional[List[str]] = None,
    use_rag: bool = False,
    use_web_search: bool = False,
    system_prompt: Optional[str] = None,
    summarizer: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    sides: Optional[List[str]] = None,
    advocate: Optional[str] = None,
) -> Dict[str, Any]:
    """Run a multi-round structured debate between two or more models. Can
    take several minutes; rounds are numbered from 0 (round 0 is each
    model's independent answer).

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {session_id, thread_id, labels, rounds, converged, synthesis,
    failed, errors, status, warnings}: see continue_debate; warnings name a
    judge or synthesizer that is also debating (it may favour its own
    arguments). Use it to see the arguments, not as a trustworthy answer:
    debating models conform to each other, so for an answer prefer
    invoke_arena's independent answers and synthesis. Two rounds (the
    default) show the arguments; more mostly add conformity and cost. A debate whose round 0 has fewer than two answers stops there.
    To pause, run fewer rounds and continue_debate later (it can add a
    message); to change the question, redirect_debate.

    Args:
        prompt: The question.
        models: Two or more different model ids.
        max_rounds: Rounds to run, 1-10 (a session runs at most 10 in all).
        convergence_threshold: Stop once every model's answer stops changing: cosine similarity to its own previous answer, 0-1. Stability, not agreement.
        mode: With both convergence_threshold and convergence_judge: "all" needs both, "any" either.
        convergence_judge: Model that judges whether the models now agree; stops the debate if so.
        synthesizer: Model that writes an argument map at the end (positions, strongest arguments, who changed position and why, what is unresolved). None: no map now; synthesize_debate writes one later, by default with a model from a provider that isn't debating.
        thread_id: An existing thread the debate belongs to; omit for a new one.
        parent_checkpoint_id: A checkpoint of thread_id the debate starts from: the models see that conversation first.
        peer_labels: "anonymous" (Participant A/B…) or "named" (model ids; models then defer to names, which costs independence).
        attachments: Local files in every round's context, at most 400,000 characters of text together; more is refused, not cut.
        use_rag: Search the thread's uploaded files every round.
        use_web_search: Web search for models that support it.
        system_prompt: Sent to every participant (and the synthesizer); continuing and redirecting reuse it.
        summarizer: Model that summarizes long lanes; reused like system_prompt.
        reasoning_effort: How hard the answering models reason: low, medium, high or max (each model's highest; list_models shows which each takes). A model without that level answers at its default, with a notice. Default: each model's default.
        sides: Sides to argue, given to the models in turn (["Yes", "No"] splits them): each argues its side whatever it thinks, so the person judging sees the strongest case for each. Round 0 is then each one's opening case. No convergence_judge with sides.
        advocate: One of the models: it answers round 0 for itself, then argues against what the others hold in common (they aren't told which one it is). No convergence_judge with it.
    """
    if len(set(models)) < 2:
        raise ToolError("A debate needs at least two different models.")
    from app.services.stances import stance_from_choices

    try:
        stance = stance_from_choices(models, sides, advocate)
    except ValueError as e:
        raise _tool_error(e)
    if parent_checkpoint_id and not thread_id:
        raise ToolError("parent_checkpoint_id needs the thread_id it belongs to.")
    if thread_id:
        await _require_thread(thread_id)
    context = _context(system_prompt, summarizer, reasoning_effort)
    documents = _attachments(attachments)
    try:
        arena_svc.resolve_models(models + [m for m in (synthesizer, convergence_judge) if m])
    except ValueError as e:
        raise _tool_error(e)

    thread_id = thread_id or f"mcp-debate-{uuid4().hex[:8]}"
    async with arena_svc.open_graph() as graph_app:
        if parent_checkpoint_id:
            from app.services.runs import fork_point

            try:
                # Before the session exists: a bad checkpoint leaves nothing behind.
                await fork_point(graph_app, thread_id, parent_checkpoint_id)
            except ValueError as e:
                raise _tool_error(e)
        try:
            session = debate_svc.create_session(
                parent_thread_id=thread_id,
                participants=models,
                termination_policy={
                    "max_rounds": max_rounds,
                    "convergence_threshold": convergence_threshold,
                    "llm_judge": convergence_judge,
                    "mode": mode,
                },
                auto_synthesize=bool(synthesizer),
                synthesizer_model=synthesizer,
                peer_labels=peer_labels,
                stance=stance,
            )
        except ValueError as e:
            raise _tool_error(e)
        return await _collect_debate(
            debate_svc.run_debate(graph_app, session["session_id"], prompt, _toggles(use_web_search, use_rag), documents,
                                  parent_checkpoint_id=parent_checkpoint_id, context=context),
            session,
        )


def _idle_session(session_id: str) -> Dict[str, Any]:
    session = db.get_debate_session(session_id)
    if not session:
        raise ToolError(f"Debate session {session_id} not found.")
    return session


@mcp.tool()
@_quiet
async def continue_debate(
    session_id: str,
    rounds: int = 1,
    inject: Optional[List[str]] = None,
    use_rag: Optional[bool] = None,
    use_web_search: Optional[bool] = None,
    system_prompt: Optional[str] = None,
    summarizer: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Run more rounds of a debate that stopped (resume after running fewer
    rounds, or after an interruption), optionally adding messages to the next
    round's prompts. The session's auto-synthesis, if set, is rewritten over
    every round. Refused while another client runs the debate.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {session_id, thread_id, labels: {model: label the models saw},
    rounds: [{round, responses: {model: text}, errors: {model: message},
    convergence_score, verdict, metrics: {model: metrics}, judge_usage}]
    (the new rounds only), converged, synthesis: answer | null, failed:
    {model: [rounds]}, errors: [message], status, total}. `metrics` is each
    reply's, as in invoke_arena; `judge_usage` the agreement judge's calls
    that round ({calls, kinds, input_tokens, output_tokens, cost_usd, …}) or
    null; `total` what this call's rounds and synthesis cost together, the
    judge and the calls made for each reply included.

    Args:
        session_id: The debate.
        rounds: How many more rounds, at least 1 (a session runs at most 10 in all).
        inject: Messages added to the next round's prompts.
        use_rag: Search the thread's uploads. Default: as the debate started.
        use_web_search: Web search. Default: as the debate started.
        system_prompt: Default: the debate's.
        summarizer: Default: the debate's.
        reasoning_effort: How hard the answering models reason: low, medium, high or max (each model's highest; list_models shows which each takes). A model without that level answers at its default, with a notice. Default: each model's default.
        force: Run although the debate is marked running: only for one left so by a backend that died.
    """
    session = _idle_session(session_id)
    async with arena_svc.open_graph() as graph_app:
        return await _collect_debate(
            debate_svc.continue_debate(
                graph_app, session_id, rounds, inject or (), _maybe_toggles(session, use_web_search, use_rag),
                context=_debate_context(session_id, system_prompt, summarizer, reasoning_effort), force=force,
            ),
            session,
        )


@mcp.tool()
@_quiet
async def redirect_debate(
    session_id: str,
    prompt: str,
    rounds: Optional[int] = None,
    attachments: Optional[List[str]] = None,
    use_rag: Optional[bool] = None,
    use_web_search: Optional[bool] = None,
    system_prompt: Optional[str] = None,
    summarizer: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Put a new question to a debate: its rounds follow the earlier ones
    (numbering continues), each participant keeping what it said; get_debate
    shows which rounds answered which question. Refused while another client
    runs the debate.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns the same shape as continue_debate.

    Args:
        session_id: The debate.
        prompt: The new question.
        rounds: Rounds on it. Default: the debate's max_rounds (a session runs at most 10 in all).
        attachments: Local files for these rounds, at most 400,000 characters of text together; more is refused, not cut. Default: the debate's.
        use_rag: Default: as the debate started.
        use_web_search: Default: as the debate started.
        system_prompt: Default: the debate's.
        summarizer: Default: the debate's.
        reasoning_effort: How hard the answering models reason: low, medium, high or max (each model's highest; list_models shows which each takes). A model without that level answers at its default, with a notice. Default: each model's default.
        force: As in continue_debate.
    """
    session = _idle_session(session_id)
    documents = _attachments(attachments)
    if rounds:
        policy = {**session["termination_policy"], "max_rounds": rounds}
        await asyncio.to_thread(db.update_debate_session, session_id, termination_policy=policy)
        session = {**session, "termination_policy": policy}
    async with arena_svc.open_graph() as graph_app:
        return await _collect_debate(
            debate_svc.run_debate(
                graph_app, session_id, prompt, _maybe_toggles(session, use_web_search, use_rag), documents,
                context=_debate_context(session_id, system_prompt, summarizer, reasoning_effort), force=force,
            ),
            session,
        )


@mcp.tool()
@_quiet
async def synthesize_debate(
    session_id: str,
    synthesizer: Optional[str] = None,
    system_prompt: Optional[str] = None,
    summarizer: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> Dict[str, Any]:
    """Write (or rewrite) a debate's argument map from every round.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {session_id, synthesis: answer} (answer.error is set when the
    synthesizer failed or ran out of time; content is then what arrived).

    Args:
        session_id: The debate.
        synthesizer: Model that writes it. Default: the session's synthesizer, else its first participant.
        system_prompt: Default: the debate's.
        summarizer: Default: the debate's.
        reasoning_effort: How hard the synthesizer reasons: low, medium, high or max. Default: the debate's.
    """
    result: Dict[str, Any] = {"session_id": session_id, "synthesis": None}
    async with arena_svc.open_graph() as graph_app:
        async for event in debate_svc.synthesize_session(graph_app, session_id, prompt="", synthesizer=synthesizer,
                                                         context=_debate_context(session_id, system_prompt, summarizer, reasoning_effort)):
            if event["type"] == "error":
                raise ToolError(event["message"])
            if event["type"] == "debate_synthesis_end":
                result["synthesis"] = _answer(event)
    return result


@mcp.tool()
@_quiet
def list_debates(thread_id: Optional[str] = None) -> Dict[str, Any]:
    """Debate sessions, newest first, optionally one thread's: {sessions:
    [{session_id, thread_id, question, questions, participants, labels,
    status, current_round, termination_policy, synthesizer_model,
    peer_labels, created_at}]}. current_round is the last round started,
    from 0."""
    db.init_db()
    return {"sessions": [debate_svc.session_view(s) for s in db.list_debate_sessions(thread_id)]}


@mcp.tool()
@_quiet
async def get_debate(session_id: str, rounds_from: int = 0, max_chars: Optional[int] = None) -> Dict[str, Any]:
    """Everything a debate said, aligned by round.

    Returns {session, question, labels: {model: label the models saw},
    rounds: [{round, question, responses: {model: text}, errors: {model:
    message}, score, metrics: {model: metrics}, judge_usage}], synthesis:
    {model, model_name, content, metrics} | null, injected: [{round,
    message}], total}. A failed answer is an errors entry, so later rounds
    keep their numbers. `metrics`, `judge_usage` and `total` are as in
    continue_debate; `total` is the whole debate's, whatever rounds_from.

    Args:
        session_id: The debate.
        rounds_from: Only rounds from this one on (0-based), to skip what you already read.
        max_chars: Cut each reply and the synthesis to this many characters.
    """
    async with arena_svc.open_graph() as graph_app:
        try:
            record = await debate_svc.debate_transcript(graph_app, session_id)
        except ValueError as e:
            raise _tool_error(e)
    record["rounds"] = [r for r in record["rounds"] if r["round"] >= rounds_from]
    if max_chars:
        for r in record["rounds"]:
            r["responses"] = {m: text[:max_chars] for m, text in r["responses"].items()}
        if record["synthesis"]:
            record["synthesis"]["content"] = record["synthesis"]["content"][:max_chars]
    return record


@mcp.tool()
@_quiet
def delete_debate(session_id: str) -> Dict[str, Any]:
    """Delete a debate and its lanes. Its thread stays if it holds anything
    else (a thread with nothing but this debate goes too). Returns {deleted}."""
    db.init_db()
    if not db.get_debate_session(session_id):
        raise ToolError(f"Debate session {session_id} not found.")
    db.delete_debate_session(session_id)
    return {"deleted": session_id}


# ─── Threads ─────────────────────────────────────────────────────


@mcp.tool()
@_quiet
def list_threads() -> Dict[str, Any]:
    """Conversation threads, most recently active first: {threads: [{id,
    title, title_derived, updated_at}]}. title_derived is true when nobody
    titled the thread: its title is then an excerpt of its first message
    (or its debate's question), or "Untitled conversation"."""
    return {"threads": threads_svc.list_threads()}


@mcp.tool()
@_quiet
def rename_thread(thread_id: str, title: str) -> Dict[str, Any]:
    """Give an existing thread a new title. Returns {thread_id, title}."""
    try:
        return {"thread_id": thread_id, "title": threads_svc.rename_thread(thread_id, title)}
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def delete_thread(thread_id: str) -> Dict[str, Any]:
    """Delete a thread with its debates, uploaded files and their search
    index. Cannot be undone. Returns {deleted}."""
    from app.services.threads import default_thread_deleter

    try:
        await asyncio.to_thread(threads_svc.delete_thread, thread_id, default_thread_deleter())
    except ValueError as e:
        raise _tool_error(e)
    return {"deleted": thread_id}


@mcp.tool()
@_quiet
async def get_thread_tree(thread_id: str, excerpt_chars: int = 300) -> Dict[str, Any]:
    """The conversation tree.

    Returns {thread_id, current_checkpoint (where a turn with no
    parent_checkpoint_id continues), nodes: [{checkpoint_id, parent, role
    (user | assistant), model, model_name, kind (synthesis | debate | null),
    turn_id (replies sent together share it), created_at, excerpt (the text
    as written), metrics (a reply's time, tokens and cost, as in
    invoke_arena; null if it recorded none)}], debates: [session_id]}. A thread holding only debates has
    no nodes yet. Checkpoint ids work with every tool that takes one.

    Args:
        thread_id: The thread.
        excerpt_chars: Characters of each message to include (up to 300).
    """
    async with arena_svc.open_graph() as graph_app:
        try:
            return await history.compact_tree(graph_app, thread_id, excerpt_chars)
        except ValueError as e:
            raise _tool_error(e)


@mcp.tool()
@_quiet
async def label_node(
    thread_id: str, node_id: str, name: Optional[str] = None, bookmarked: Optional[bool] = None
) -> Dict[str, Any]:
    """Name a node's branch and/or bookmark it; get_thread_tree shows both.

    Returns {thread_id, node_id, name, bookmarked}.

    Args:
        thread_id: The thread.
        node_id: The node (a checkpoint id from get_thread_tree).
        name: The branch name (at most 80 characters); an empty string clears it. Omit to keep it.
        bookmarked: True to bookmark, False to remove the bookmark. Omit to keep it.
    """
    from app.services import subtree

    if name is None and bookmarked is None:
        raise ToolError("Give a name and/or bookmarked.")
    async with arena_svc.open_graph() as graph_app:
        try:
            return await subtree.label_node(graph_app, thread_id, node_id, name=name, bookmarked=bookmarked)
        except ValueError as e:
            raise _tool_error(e)


@mcp.tool()
@_quiet
async def summarize_subtree(
    thread_id: str, node_id: str, model: Optional[str] = None, clear: bool = False
) -> Dict[str, Any]:
    """Summarize a node and everything that branches from it, stored on the
    node (get_thread_tree shows it as subtree_summary). One summarizer call;
    nothing is added to the conversation.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {thread_id, node_id, summary, model, nodes, usage} (summary null
    after clear; `usage` is what the call cost, as in review_answers).

    Args:
        thread_id: The thread.
        node_id: The node whose subtree to summarize (a checkpoint id from get_thread_tree).
        model: The model that writes it. Default: the app's summarizer.
        clear: Forget the node's summary instead.
    """
    from app.services import subtree

    async with arena_svc.open_graph() as graph_app:
        try:
            if clear:
                await subtree.clear_subtree_summary(graph_app, thread_id, node_id)
                return {"thread_id": thread_id, "node_id": node_id, "summary": None, "model": None, "nodes": None}
            return await subtree.summarize_subtree(graph_app, thread_id, node_id, model=model)
        except ValueError as e:
            raise _tool_error(e)


@mcp.tool()
@_quiet
async def vote_answers(
    thread_id: str,
    outcome: Literal["best", "tie", "all_bad"],
    turn: Optional[str] = None,
    best: Optional[str] = None,
    reason: Optional[str] = None,
    task_type: str = "general",
) -> Dict[str, Any]:
    """Record a person's vote on a turn's answers: the best one, a tie, or
    all bad (one vote per turn; voting again replaces it). Only a vote the
    person gave belongs here; a model's judgment is review_answers.

    Returns the stored vote: {thread_id, turn_id, outcome, winner_checkpoint_id,
    answers: [{checkpoint_id, model, model_name, letter}], reason, task_type,
    blind, created_at}.

    Args:
        thread_id: The thread.
        outcome: "best", "tie" or "all_bad".
        turn: The turn's id or one of its replies' checkpoint. Default: the latest turn.
        best: With outcome "best": the best answer's checkpoint id, or its blind letter.
        reason: Why (optional, at most 500 characters).
        task_type: general, coding, writing, research, reasoning or other.
    """
    from app.services import votes

    async with arena_svc.open_graph() as graph_app:
        try:
            turn_id = turn or await votes.latest_turn(graph_app, thread_id)
            return await votes.vote_turn(graph_app, thread_id, turn_id, outcome, best=best, reason=reason,
                                         task_type=task_type, blind=bool(best and len(best) == 1))
        except ValueError as e:
            raise _tool_error(e)


@mcp.tool()
@_quiet
def list_votes(thread_id: Optional[str] = None) -> Dict[str, Any]:
    """The person's votes, newest first (every thread's, or one's).

    Returns {votes: [vote, as vote_answers returns it]}.

    Args:
        thread_id: Only this thread's votes.
    """
    from app.services import votes

    return {"votes": votes.votes_of(thread_id)}


@mcp.tool()
@_quiet
def vote_stats(task_type: Optional[str] = None) -> Dict[str, Any]:
    """Win rates per model from the person's votes, pairwise (a best answer
    wins over each other answer of its turn; a tie ties every pair; "all bad"
    is counted apart, never as a loss).

    Returns {task_type, task_types: {type: count}, votes, models: [{model,
    model_name, wins, losses, ties, all_bad, votes, win_rate}]}.

    Args:
        task_type: Only votes on this kind of task.
    """
    from app.services import votes

    try:
        return votes.vote_stats(task_type)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def delete_vote(thread_id: str, turn: str) -> Dict[str, Any]:
    """Remove a turn's vote.

    Returns {thread_id, turn_id, deleted: true}.

    Args:
        thread_id: The thread.
        turn: The turn's id or one of its replies' checkpoint.
    """
    from app.core import database as db
    from app.services import votes

    async with arena_svc.open_graph() as graph_app:
        try:
            turn_id = (await votes.turn_answers(graph_app, thread_id, turn))["turn_id"]
        except ValueError as e:
            raise _tool_error(e)
    if not await asyncio.to_thread(db.delete_answer_vote, thread_id, turn_id):
        raise ToolError(f"No vote on turn {turn_id}.")
    return {"thread_id": thread_id, "turn_id": turn_id, "deleted": True}


@mcp.tool()
@_quiet
async def get_thread_context(
    thread_id: str, checkpoint_id: Optional[str] = None, models: Optional[List[str]] = None
) -> Dict[str, Any]:
    """How much of the conversation the next turn from a branch point would
    send each model, and whether it would answer from a summary. Approximate:
    one tokenizer for every provider, before the new message, recalled
    excerpts and attached documents.

    Returns {thread_id, checkpoint_id, models: [{model, tokens (sent),
    history_tokens (the whole path), messages, summarized (a summary
    exists), from_summary (the turn jumps to it), summarizes_next (the turn
    writes a new one first), soft_limit, context_window}]}.

    Args:
        thread_id: The thread.
        checkpoint_id: The branch point. Default: where the thread continues.
        models: Models to measure for. Default: the model that answered there.
    """
    async with arena_svc.open_graph() as graph_app:
        try:
            return await history.context_report(graph_app, thread_id, checkpoint_id, models or [])
        except ValueError as e:
            raise _tool_error(e)


@mcp.tool()
@_quiet
async def get_thread_messages(thread_id: str, checkpoint_id: Optional[str] = None) -> Dict[str, Any]:
    """The conversation on one path of a thread, oldest first, as the chat
    view shows it (synthesis prompts left out). A summary of earlier history
    is a message with role "system" and kind "summary": replies after it were
    written from it, not from the messages above it.

    Returns {thread_id, checkpoint_id, messages: [{role (user | assistant |
    system), content, model, model_name, kind, checkpoint_id, turn_id,
    sources, metrics (a reply's time, tokens and cost, as in invoke_arena),
    context (what a reply's call saw: tokens, pruned, recalled excerpts;
    null for older replies)}]}.

    Args:
        thread_id: The thread.
        checkpoint_id: The path to read up to (a reply's id reads that branch). Default: where the thread continues.
    """
    async with arena_svc.open_graph() as graph_app:
        try:
            if checkpoint_id:
                messages = await history.path_at(graph_app, thread_id, checkpoint_id)
            else:
                await history.compact_tree(graph_app, thread_id, 0)  # raises for an unknown thread
                messages = (await history.thread_tree(graph_app, thread_id))["messages"]
        except ValueError as e:
            raise _tool_error(e)
    keep = ("role", "content", "model", "model_name", "kind", "checkpoint_id", "turn_id", "sources", "metrics", "context")
    return {"thread_id": thread_id, "checkpoint_id": checkpoint_id,
            "messages": [{k: m.get(k) for k in keep} for m in messages]}


@mcp.tool()
@_quiet
async def search_thread(thread_id: str, query: str) -> Dict[str, Any]:
    """Find messages containing query (case-insensitive, two characters or
    more) on any branch of a thread.

    Returns {thread_id, query, results: [{checkpoint_id, role, model,
    excerpt, timestamp}]} (at most 20; the checkpoint is the message's tree
    node).

    Args:
        thread_id: The thread.
        query: Text to find.
    """
    async with arena_svc.open_graph() as graph_app:
        try:
            results = await history.search_thread(graph_app, thread_id, query)
        except ValueError as e:
            raise _tool_error(e)
    return {"thread_id": thread_id, "query": query, "results": results}


@mcp.tool()
@_quiet
async def diff_answers(thread_id: str, checkpoint_a: str, checkpoint_b: str) -> Dict[str, Any]:
    """What differs between two replies of a thread: prose sentence by
    sentence (markdown formatting ignored), then word by word inside a
    changed sentence; code and JSON line by line (JSON with sorted keys, so
    key order and whitespace don't count). Reads only.

    Returns {thread_id, a: {checkpoint_id, model, model_name}, b: {...},
    summary_text ("12 sentences the same, 3 changed, 2 only in A, 1 only in
    B"), summary: {sentences: {same, changed, only_a, only_b}, lines: {...}},
    identical, rows: [{op: same | only_a | only_b, kind (sentence | code |
    json), text} | {op: changed, kind, a, b, segments: [{op: same | removed |
    added, text}]}]} in reading order.

    Args:
        thread_id: The thread both replies are on.
        checkpoint_a: One reply's checkpoint id (A), e.g. from invoke_arena or get_thread_tree.
        checkpoint_b: The other reply's checkpoint id (B).
    """
    async with arena_svc.open_graph() as graph_app:
        try:
            return await history.diff_answers(graph_app, thread_id, checkpoint_a, checkpoint_b)
        except ValueError as e:
            raise _tool_error(e)


# ─── Saved cases ─────────────────────────────────────────────────


@mcp.tool()
@_quiet
async def save_case(thread_id: str, turn: str, title: Optional[str] = None) -> Dict[str, Any]:
    """Save one turn as a case to replay on other models later: its
    question, the conversation before it, its attached documents, the
    settings that shaped its answers (web search, document search, system
    prompt, summarizer, Deliberation), every answer with its metrics, and
    the person's vote on them. Everything is copied: the case outlives the
    thread.

    Returns the case: {case_id, title, question, created_at,
    source_thread_id, source_turn_id, history: [{role, kind, content, model,
    model_name}], summarized, documents: [{name, characters}], settings,
    answers: [{model, model_name, content, metrics, checkpoint_id}], total,
    vote, best_model, replays: []}.

    Args:
        thread_id: The turn's thread.
        turn: The turn's id, or one of its replies' checkpoint ids (get_thread_tree); the history is read from that reply's branch.
        title: A title for the case. Default: the question, shortened.
    """
    from app.services import cases

    try:
        async with arena_svc.open_graph() as graph_app:
            return await cases.save_case(graph_app, thread_id, turn, title=title)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
def list_cases() -> Dict[str, Any]:
    """Every saved case, newest first.

    Returns {cases: [{case_id, title, question, created_at,
    source_thread_id, models, model_names, voted, replay_count,
    last_replayed_at}]}.
    """
    from app.services import cases

    db.init_db()
    return {"cases": cases.list_cases()}


@mcp.tool()
@_quiet
def get_case(case_id: str) -> Dict[str, Any]:
    """A saved case and every replay of it, newest first.

    Returns the case as save_case does, with replays: [{replay_id,
    thread_id, created_at, models, total, results: [{model, model_name,
    content, checkpoint_id, error, metrics, baseline, diff}]}] (as
    replay_case returns them).

    Args:
        case_id: The case (list_cases).
    """
    from app.services import cases

    db.init_db()
    try:
        return cases.get_case(case_id)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
def delete_case(case_id: str) -> Dict[str, Any]:
    """Delete a saved case and its replay records; the threads its replays
    ran in stay. Cannot be undone. Returns {deleted: case_id}.

    Args:
        case_id: The case (list_cases).
    """
    from app.services import cases

    db.init_db()
    try:
        cases.delete_case(case_id)
    except ValueError as e:
        raise _tool_error(e)
    return {"deleted": case_id}


@mcp.tool()
@_quiet
async def replay_case(case_id: str, models: Optional[List[str]] = None) -> Dict[str, Any]:
    """Ask models a saved case's question again, in a new thread seeded
    with the case's history, documents and settings (the source thread is
    never touched), and compare: each new answer is diffed against the
    case's answer from the same model, or against the answer the person
    voted best when the model is new to the case. Costs one model call per
    model; the result names the cost. Stored with the case.

    Call it directly, also when it takes minutes: a client that supports
    background tasks, or the platform in front of this server, runs a long
    call in the background and hands back its result when it is done.

    Returns {replay_id, case_id, title, question, thread_id, created_at,
    models, total (time, tokens and cost summed), results: [{model,
    model_name, content, checkpoint_id, error, metrics, baseline: {model,
    model_name, reason: same_model | voted_best} | null, diff: {summary_text,
    summary, identical, rows} | null}]}. A model that failed has an error
    and no diff; a new model in a case nobody voted on has no baseline.

    Args:
        case_id: The case (list_cases).
        models: Models to answer (list_models ids). Default: the case's own models.
    """
    from app.services import cases

    try:
        async with arena_svc.open_graph() as graph_app:
            return await cases.replay_case(graph_app, case_id, models)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def delete_branch(thread_id: str, checkpoint_id: str) -> Dict[str, Any]:
    """Delete a message and everything below it on the tree (any id of that
    message works). The thread's start can't be deleted: use delete_thread.
    Cannot be undone. Returns {thread_id, checkpoint_id, deleted_count}."""
    async with arena_svc.open_graph() as graph_app:
        try:
            deleted = await history.delete_branch(graph_app, thread_id, checkpoint_id)
        except ValueError as e:
            raise _tool_error(e)
    if not deleted:
        raise ToolError(f"Checkpoint {checkpoint_id} not found on thread {thread_id}.")
    return {"thread_id": thread_id, "checkpoint_id": checkpoint_id, "deleted_count": deleted}


@mcp.tool()
@_quiet
async def upload_document(thread_id: str, path: str) -> Dict[str, Any]:
    """Upload a local file (.pdf .txt .md .csv, up to 10 MB) to a thread:
    turns with use_rag search it from then on (attachments, by contrast, put
    a file's whole text in one turn). Uploading the same file again replaces
    it. The thread may be new: upload before its first message.

    Returns {thread_id, filename, chunks}.

    Args:
        thread_id: The thread whose turns search the file.
        path: Local path of the file.
    """
    from app.services import rag
    from app.services.uploads import upload_file

    if "::" in thread_id:
        raise ToolError(f"{thread_id} is part of a debate; upload to its thread instead.")
    await asyncio.to_thread(db.init_db)
    try:
        uploaded = await asyncio.to_thread(upload_file, thread_id, path, rag.index_document, ThreadDocumentStore())
    except ValueError as e:
        raise _tool_error(e)
    return {"thread_id": thread_id, **uploaded}


@mcp.tool()
@_quiet
async def get_branch_answers(thread_id: str) -> Dict[str, Any]:
    """The latest answer on every branch tip of a thread, syntheses
    included: {thread_id, answers: [answer]}. For "the answers to the latest
    question" use synthesize_answers' default or get_thread_tree's turn_id."""
    await _require_thread(thread_id)
    async with arena_svc.open_graph() as graph_app:
        answers = await arena_svc.latest_branch_answers(graph_app, thread_id)
    if not answers:
        raise ToolError(f"Thread {thread_id} has no answers yet.")
    return {"thread_id": thread_id, "answers": [_answer(a) for a in answers]}


@mcp.tool()
@_quiet
async def get_thread_summary(thread_id: str) -> Dict[str, Any]:
    """The thread's latest context summary, if one was written (summaries
    exist once a thread outgrows a model's budget), and the latest answer on
    its most recent path: {thread_id, context_summary, latest_answer: {model,
    content} | null, thesis}. `thesis` is always null: the rolling thesis is
    no longer maintained."""
    async with arena_svc.open_graph() as graph_app:
        state = await graph_app.aget_state({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
    if not state.values:
        raise ToolError(f"Thread {thread_id} not found or has no messages yet.")
    messages = state.values.get("messages", [])
    summary = next((summary_text(m) for m in reversed(messages) if is_summary_message(m)), None)
    last_ai = next((m for m in reversed(messages) if getattr(m, "type", "") == "ai"), None)
    return {
        "thread_id": thread_id,
        "context_summary": summary,
        "latest_answer": (
            {"model": getattr(last_ai, "name", None), "content": extract_text(last_ai.content)}
            if last_ai is not None else None
        ),
        "thesis": None,
    }


@mcp.tool()
@_quiet
async def get_thread_status(thread_id: str) -> Dict[str, Any]:
    """The thread's title, the latest model and message count on its most
    recent path, and where a turn with no parent continues: {thread_id,
    title, active_model, message_count, checkpoint_id, thesis}. `thesis` is
    always null (kept for existing callers)."""
    async with arena_svc.open_graph() as graph_app:
        state = await graph_app.aget_state({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
        if not state.values:
            raise ToolError(f"Thread {thread_id} not found or has no messages yet.")
        tree = await history.compact_tree(graph_app, thread_id, 0)
    return {
        "thread_id": thread_id,
        "title": db.get_thread_title(thread_id),
        "active_model": state.values.get("active_peer"),
        "thesis": None,
        "message_count": len(state.values.get("messages", [])),
        "checkpoint_id": tree["current_checkpoint"],
    }


# ─── Jobs: start now, collect later ──────────────────────────────

# Model calls an arena turn stopped waiting for, finishing into their turn
# (arena.LateAnswers): the provider bills them either way.
LATE = arena_svc.LateAnswers()

# The tools a job may run: the long ones. A job runs the tool's own body,
# so it answers and fails exactly as the tool does.
JOBS = Jobs({fn.__name__: fn for fn in (
    invoke_arena, synthesize_answers, list_answer_components, review_answers, check_issues, run_debate,
    continue_debate, redirect_debate, synthesize_debate, replay_case, summarize_subtree,
)})
# brunna's notice that a newer version took over (services/drain.py): take
# no new jobs, finish what is held, then exit. What is held: tool calls in
# flight (this notice's own handling isn't one), jobs, late answers.
DRAIN = Drain(lambda: _IN_FLIGHT[0] + JOBS.running() + LATE.running)
DRAINING = ("This server is being replaced by a newer version and takes no new jobs; "
            "start it again, and the new server runs it.")
# A client that opts in (the MCP tasks extension) calls a job's tool
# directly and gets a task, which is that job (app/mcp_tasks.py).
mcp.add_extension(JobTasks(JOBS, refusal=lambda: DRAINING if DRAIN.draining else None))


class _DrainParams(mcp_types.NotificationParams):
    v: int = 1


async def _on_drain(_ctx, _params) -> None:
    DRAIN.begin()


mcp._mcp_server.add_notification_handler(DRAIN_METHOD, _DrainParams, _on_drain)

# job_status waits at most this long: a platform may forward one call at a
# time, and a waiting status call would hold the others.
MAX_WAIT_S = 60


@mcp.tool()
@_quiet
async def start_job(tool: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Start a tool call as a job and return at once: {job_id, tool,
    status: "running", elapsed_s, error, thread_id, session_id}. Read it
    with job_status and job_result. Not the usual way to make a long call:
    call the tool directly, and a client that supports background tasks (or
    the platform in front of this server) runs it in the background. Use a
    job only when the client can't, and you need to do something else while
    the call runs. A job runs the tool exactly as
    calling it would, with the same arguments and result. It runs in this
    server process, and its status and result are kept with the data, so a
    later session can still read them; if this server ends first, a running
    job is reported "lost" (what it wrote stays in its thread or debate). The tools a job runs:
    invoke_arena, synthesize_answers, list_answer_components, review_answers,
    check_issues, run_debate, continue_debate, redirect_debate,
    synthesize_debate, replay_case, summarize_subtree.

    Args:
        tool: The tool to run, e.g. "invoke_arena".
        arguments: That tool's arguments, as you would pass them to it.
    """
    if DRAIN.draining:
        raise ToolError(DRAINING)
    try:
        return await JOBS.start(tool, arguments)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def job_status(job_id: str, wait_seconds: float = 0) -> Dict[str, Any]:
    """A job's status: {job_id, tool, status: running | done | failed |
    cancelled | lost (the server running it ended first), elapsed_s, error,
    thread_id, session_id}. Never the result
    itself: job_result returns that once the status is done. Only for a job
    started with start_job; a tool called directly needs no polling.

    Args:
        job_id: From start_job.
        wait_seconds: Wait up to this long (at most 60) for the job to finish before answering. Default: answer at once.
    """
    try:
        return await JOBS.status(job_id, min(max(wait_seconds, 0), MAX_WAIT_S))
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def job_result(job_id: str) -> Dict[str, Any]:
    """A finished job's result: {job_id, tool, status, elapsed_s, error,
    result}, where result is what the tool returns (e.g. invoke_arena's
    {thread_id, answers, synthesis, warnings, …}). Raises while the job
    still runs (job_status says when it is done), and when it failed or was
    cancelled, with why. Only for a job started with start_job.

    Args:
        job_id: From start_job.
    """
    try:
        status = await JOBS.status(job_id)
        record = await JOBS.get(job_id)
    except ValueError as e:
        raise _tool_error(e)
    if status["status"] == "running":
        raise ToolError(f"Job {job_id} is still running ({status['elapsed_s']} s); ask job_status.")
    if status["status"] != "done":
        raise ToolError(f"Job {job_id} {status['status']}: {status['error']}")
    return {**status, "result": record.get("result")}


@mcp.tool()
@_quiet
async def cancel_job(job_id: str) -> Dict[str, Any]:
    """Stop a running job and wait for it to settle; returns its status.
    What it already wrote stays (a debate is left interrupted, and
    continue_debate resumes it).

    Args:
        job_id: From start_job.
    """
    try:
        return await JOBS.cancel(job_id)
    except ValueError as e:
        raise _tool_error(e)


@mcp.tool()
@_quiet
async def list_jobs() -> Dict[str, Any]:
    """Your project's jobs (the last 50), newest first: {jobs: [{job_id,
    tool, status, elapsed_s, error, thread_id, session_id}]}. status "lost":
    the server running it ended before it finished."""
    return {"jobs": await JOBS.list()}


if __name__ == "__main__":
    # The entry point reads backend/.env; importing this module (tests) doesn't.
    # A server runs for days: a key changed in the file afterwards is read
    # again before the next tool call and the next model call, without a restart.
    from app.core.keyfile import KeyFile
    from app.core.storage import env_file
    from app.llm.factory import KeyRefreshing, default_model_factory, install_model_factory
    from app.services.keys import KEY_NAMES

    if path := env_file():
        KEYS = KeyFile(path, KEY_NAMES)
        KEYS.load()
        install_model_factory(KeyRefreshing(default_model_factory(), KEYS.refresh))
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    from app.core.storage import Storage, set_storage

    set_storage(Storage.from_env())
    from app.services.caller import enter_caller

    # Which project this server answers, recorded with every call it makes
    # (and required before any model call when CRUCIBLE_REQUIRE_CALLER is set).
    enter_caller(os.environ)
    # A client stops its server by closing stdin, then SIGTERM, then SIGKILL,
    # a couple of seconds apart: a debate still running may not settle in
    # that time. On the way out (SIGTERM included), mark what this process
    # still holds as interrupted, so it isn't left "running" for good.
    import atexit
    import signal

    def _terminated(*_):
        # Settle first: shutting the event loop down waits for model calls
        # still on worker threads, and SIGKILL follows soon.
        debate_svc.settle_held_claims()
        sys.exit(0)

    atexit.register(debate_svc.settle_held_claims)
    signal.signal(signal.SIGTERM, _terminated)
    def _drained():
        # Idle by now, so nothing is cut off. Leave at once: a normal exit
        # waits for the thread reading stdin, which the client keeps open.
        debate_svc.settle_held_claims()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)

    DRAIN.exit = _drained
    mcp.run()
