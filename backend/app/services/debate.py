"""
Debate session coordinator.

Orchestrates multi-round, multi-model debates. Each model gets its own
LangGraph thread ("{parent_thread_id}::{session_id}::{model_id}"). Rounds
progress through independent answers (round 0) → cross-examination, where
each model reads its peers as the session's PeerPresentation shows them
(services/peers.py) → an optional synthesis, which maps the arguments for the
user rather than declaring a consensus: debating models converge on
majorities and confident peers, so their agreement is not evidence.

Yields typed event dicts consumed by the WebSocket handler in api/debate.py.
"""

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Container, Mapping, Optional, Sequence
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage

from app.registry import MODEL_REGISTRY, display_name
from app.core import database as db
from app.services.convergence import build_convergence_check
from app.services.context import DEFAULT_CONTEXT, ContextSettings
from app.services.documents import DOCUMENT_THREAD_CONFIG_KEY, check_documents, turn_documents
from app.services.peers import (
    DEFAULT_PEER_LABELS,
    PEER_PRESENTATIONS,
    PeerPresentation,
    labelled,
    peer_presentation,
)
from app.services.stances import OPEN, Stance, check_stance, noted, stance_from
from app.services.synthesis import build_synthesis_prompt
from app.services.referee import default_synthesizer  # noqa: F401  (debate.default_synthesizer)
from app.services.runs import (
    DEBATE_RECORD_KEY,
    seed_thread,
    seeded_message_count,
    thread_config,
)
from app.services.message_format import incomplete_warning
from app.services.metrics import message_metrics, snapshot_day, turn_total, usage_summary, utc_day
from app.utils.helpers import extract_text

log = logging.getLogger(__name__)

# ─── Constants ───────────────────────────────────────────────────────────────

# Per-model budget for one round's graph run (summarise → draft and the
# pass-through nodes after it). A reply whose draft already finished is kept
# even if the later nodes run past it. Longer at high effort (model_timeout).
# At 120 s today's reasoning models missed rounds: at default effort GPT-6.3
# Astra takes 137 s at the median and Grok 4.7 12 minutes (2026-12).
MODEL_TIMEOUT_SECONDS = 900


def model_timeout(context: ContextSettings) -> int:
    """How long one model's whole graph run may take in a round or a
    synthesis: longer for a model asked to reason hard."""
    from app.llm.effort import timeout_factor

    return MODEL_TIMEOUT_SECONDS * timeout_factor(context.reasoning_effort)

# Rounds a session runs unless it asks for others. Kept low: across studies,
# later rounds pull models toward each other's answers (conformity) more
# than toward correct ones, and most of debate's gain over one answer is the
# majority of the independent first round. Round 1 plus one exchange shows
# the arguments; more rounds mostly add cost. The only copy: the CLI, MCP and
# GET /models (`limits.default_debate_rounds`, which the web UI seeds from)
# read it.
DEFAULT_ROUNDS = 2
# Rounds a session may ask for. The API has no authentication, so this bounds
# what one request can spend: rounds × participants model calls. A spend
# limit, not a recommendation.
MAX_ROUNDS = 10


@dataclass
class DebateControl:
    """Live controls for a running debate, owned by the run (services/live.py
    keeps it with the run, so every socket attached to the debate reaches
    the same object).

    Pause takes effect between rounds; injected messages are added to the
    next round's prompts. Both live in memory: a debate runs in this process
    only, and a server restart interrupts it.
    """

    resumed: asyncio.Event = field(default_factory=asyncio.Event)
    injected: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.resumed.set()

    @property
    def paused(self) -> bool:
        return not self.resumed.is_set()

    def pause(self) -> None:
        self.resumed.clear()

    def resume(self) -> None:
        self.resumed.set()

    def inject(self, message: str) -> None:
        self.injected.append(message)

    def take_injected(self) -> list[str]:
        taken, self.injected = self.injected, []
        return taken


def make_thread_id(parent_thread_id: str, session_id: str, model_id: str) -> str:
    """A participant's sub-thread. Scoped to the session: two debates on one
    parent thread must not read, draw or delete each other's rounds."""
    return f"{parent_thread_id}::{session_id}::{model_id}"


def make_synthesis_thread_id(parent_thread_id: str, session_id: str) -> str:
    return f"{parent_thread_id}::{session_id}::{db.SYNTHESIS_KEY}"


# ─── Session factory ─────────────────────────────────────────────────────────


def check_session_config(
    participants: list[str],
    termination_policy: Mapping[str, Any],
    synthesizer_model: Optional[str] = None,
    known_models: Container[str] = MODEL_REGISTRY,
    peer_labels: str = DEFAULT_PEER_LABELS,
    stance: Optional[Mapping[str, Any]] = None,
) -> None:
    """Raise ValueError (with a caller-facing message) if a debate can't run as asked.

    Every round costs one call per participant, so the round count is bounded;
    each model a debate will call must be one the app offers.
    """
    if len(participants) != len(set(participants)):
        dupes = sorted({m for m in participants if participants.count(m) > 1})
        raise ValueError(f"Each model can take part only once: {', '.join(dupes)}")
    if len(participants) < 2:
        raise ValueError("A debate requires at least 2 participants")
    judge = termination_policy.get("llm_judge")
    unknown = [m for m in [*participants, synthesizer_model, judge] if m and m not in known_models]
    if unknown:
        raise ValueError(f"Unknown models: {', '.join(unknown)}")
    rounds = termination_policy.get("max_rounds", DEFAULT_ROUNDS)
    if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= MAX_ROUNDS:
        raise ValueError(f"max_rounds must be between 1 and {MAX_ROUNDS}")
    if termination_policy.get("mode", "all") not in ("all", "any"):
        raise ValueError("mode must be 'all' or 'any'")
    if peer_labels not in PEER_PRESENTATIONS:
        raise ValueError(f"peer_labels must be one of: {', '.join(PEER_PRESENTATIONS)}")
    check_stance(stance, participants, judge)


def role_warnings(session: Mapping[str, Any]) -> list[str]:
    """The session's judge or synthesizer is also debating: shown wherever a
    debate is started or read, since both read the debate's answers and
    models tend to favour arguments they wrote."""
    participants = set(session["participants"])
    warnings = []
    synthesizer = db.session_synthesizer(dict(session))
    if (session.get("auto_synthesize") or session.get("synthesizer_model")) and synthesizer in participants:
        warnings.append(
            f"{display_name(synthesizer)} writes the argument map and is also debating. Models tend to favour "
            "arguments they wrote; a model from a provider that isn't debating reads the debate more evenly."
        )
    judge = (session.get("termination_policy") or {}).get("llm_judge")
    if judge and judge in participants:
        warnings.append(
            f"{display_name(judge)} judges agreement and is also debating. Models tend to favour their own "
            "answers; a model from a provider that isn't debating judges more evenly."
        )
    return warnings


def create_session(
    parent_thread_id: str,
    participants: list[str],
    termination_policy: dict[str, Any],
    auto_synthesize: bool = False,
    synthesizer_model: Optional[str] = None,
    known_models: Container[str] = MODEL_REGISTRY,
    peer_labels: str = DEFAULT_PEER_LABELS,
    stance: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    check_session_config(participants, termination_policy, synthesizer_model, known_models, peer_labels, stance)
    # Resolved now and stored: a later synthesis of this session uses the same
    # model even if the keys change (sessions stored without one fall back to
    # their first participant in db.session_synthesizer).
    synthesizer_model = synthesizer_model or default_synthesizer(participants)
    session_id = f"debate-{uuid4().hex[:12]}"
    # Stored, not derived, so the id scheme can change without losing the
    # threads of sessions created under an older one.
    thread_ids = {m: make_thread_id(parent_thread_id, session_id, m) for m in participants}
    thread_ids[db.SYNTHESIS_KEY] = make_synthesis_thread_id(parent_thread_id, session_id)
    session = {
        "session_id": session_id,
        "parent_thread_id": parent_thread_id,
        "participants": participants,
        "thread_ids": thread_ids,
        "current_round": 0,
        "status": "pending",
        "termination_policy": termination_policy,
        "auto_synthesize": auto_synthesize,
        "synthesizer_model": synthesizer_model,
        # Stored so a restored session (a redirect, a later synthesis) keeps
        # presenting peers the way its earlier rounds did.
        "peer_labels": peer_labels,
        # How they were told to argue; every later call (redirect, continue,
        # synthesis) reads it from here. None: an open debate.
        "stance": stance_from(stance).describe() if stance and stance.get("mode") != "open" else None,
    }
    db.create_debate_session(session)
    return session


def session_peers(session: Mapping[str, Any]) -> PeerPresentation:
    """How this session's participants are shown to each other, the judge and the synthesizer."""
    participants = list(dict.fromkeys(session["participants"]))
    return peer_presentation(session.get("peer_labels"), session["session_id"], participants)


def session_stance(session: Mapping[str, Any]) -> Stance:
    """How this session's participants were told to argue (services/stances.py)."""
    return stance_from(session.get("stance"))


def stance_notes(session: Mapping[str, Any]) -> dict[str, str]:
    """model id → what it was told to argue, for the person reading the
    debate; empty for an open debate."""
    stance = session_stance(session)
    return {m: note for m in session["participants"] if (note := stance.note(m))}


def peer_legend(session: Mapping[str, Any]) -> dict[str, str]:
    """model id → the label the models used for it, for the reader of the
    debate; empty when the models saw each other's ids."""
    peers = session_peers(session)
    labels = {m: peers.label(m) for m in session["participants"]}
    return {m: label for m, label in labels.items() if label != m}


# ─── Core coordinator ────────────────────────────────────────────────────────


class DebateRefused(ValueError):
    """The debate can't run as asked (another client runs it, the round cap,
    a checkpoint that doesn't exist); the message says why."""


async def run_debate(
    graph_app,
    session_id: str,
    prompt: str,
    toggles: Optional[dict[str, Any]] = None,
    documents: Optional[dict[str, str]] = None,
    parent_checkpoint_id: Optional[str] = None,
    control: Optional[DebateControl] = None,
    context: Optional[ContextSettings] = None,
    *,
    document_names: Optional[Sequence[str]] = None,
    force: bool = False,
) -> AsyncGenerator[dict[str, Any], None]:
    """Run a debate on ``prompt``. Yields event dicts:

    debate_session_created, debate_round_start,
    stream_start, stream_token, stream_end,
    debate_round_end (with the round's ``verdict`` when an early-stop check ran),
    debate_converged, debate_synthesis_start, debate_synthesis_end,
    debate_session_status, error

    A session with rounds already is redirected: the new question is stored
    and its rounds follow the earlier ones, each lane keeping what was said.
    A fresh session may start from ``parent_checkpoint_id`` of the parent
    thread. ``toggles`` and ``context`` (None: the start's, as stored) apply
    to every round. The run owns the session's status: it claims the session
    (refused while another client runs it, unless ``force``) and leaves it
    completed, or interrupted if it stops early.
    """
    async with _claimed(session_id, force) as claim:
        if claim.refusal:
            yield claim.refusal
            return
        session = claim.session
        done = await debate_rounds(graph_app, session)
        start = _rounds_run(done)
        policy = session["termination_policy"]
        from app.services.chat import check_message

        try:
            rounds = _rounds_allowed(start, policy.get("max_rounds", DEFAULT_ROUNDS))
            toggles, context = _run_settings(session, toggles, context)
            check_message(prompt)
            check_documents(documents)
            if parent_checkpoint_id and start:
                raise DebateRefused("A debate that has rounds can't start again from a checkpoint; redirect it instead.")
            parent_thread_id = session["parent_thread_id"]
            if parent_checkpoint_id:
                parent = await graph_app.aget_state(thread_config(parent_thread_id, parent_checkpoint_id))
                if parent is None or parent.created_at is None:
                    # Seeding from it would quietly start the debate from nothing.
                    raise DebateRefused(f"Checkpoint {parent_checkpoint_id} not found on thread {parent_thread_id}.")
            if not documents and document_names is not None:
                # Files already kept for the parent thread (uploaded, or attached before).
                document_names = await turn_documents(
                    context.apply(thread_config(parent_thread_id)), None, document_names)
        except ValueError as e:
            yield _error(session_id, str(e))
            return

        # A debate started from a fresh session writes only to its sub-threads,
        # so the parent has no checkpoints; without a title row list_threads
        # never shows it and the debate can't be found again in the sidebar.
        from app.services.chat import name_new_thread

        await name_new_thread(parent_thread_id, prompt or ", ".join(session["participants"]), kind="debate")
        claim.ran()
        yield _created(session, prompt)

        if parent_checkpoint_id:
            await seed_from_parent(
                graph_app, parent_thread_id, parent_checkpoint_id,
                [session["thread_ids"][m] for m in _participants(session)],
            )
            await asyncio.to_thread(db.update_debate_session, session_id, parent_checkpoint_id=parent_checkpoint_id)
        if not start:
            # What continuing and redirecting reuse when they name nothing.
            await asyncio.to_thread(db.update_debate_session, session_id, settings={
                "system_prompt": context.system_prompt, "summarizer": context.summarizer,
                "reasoning_effort": context.reasoning_effort, "toggles": dict(toggles),
            })
        await asyncio.to_thread(db.append_debate_entry, session_id, "questions", {"round": start, "prompt": prompt})

        # The start frame's documents are in context for every round. Their
        # content is stored once, for the parent thread; each participant's
        # turns name the files and read them from there. A redirect without
        # documents keeps the debate's.
        if documents:
            document_names = await turn_documents(context.apply(thread_config(parent_thread_id)), documents, None)
        elif document_names is None:
            document_names = await _debate_documents(graph_app, session)

        async for event in _run_rounds(
            graph_app, db.get_debate_session(session_id) or session, prompt, toggles, document_names,
            control or DebateControl(), context,
            start_round=start, rounds=rounds, previous={}, question_round=start,
        ):
            if event.get("type") == "debate_session_status" and event.get("status") == "completed":
                claim.completed()
            yield event


async def continue_debate(
    graph_app,
    session_id: str,
    rounds: int = 1,
    inject: Sequence[str] = (),
    toggles: Optional[dict[str, Any]] = None,
    control: Optional[DebateControl] = None,
    context: Optional[ContextSettings] = None,
    *,
    force: bool = False,
) -> AsyncGenerator[dict[str, Any], None]:
    """Run ``rounds`` more rounds of a debate that stopped (finished, stopped
    early, paused by ending the run, or interrupted), with ``inject`` added to
    the first new round's prompts. Same events as run_debate.

    This is how a client without a live connection pauses (run fewer
    rounds), resumes and injects: every round reads the previous one from the
    sub-threads, so nothing about a running debate needs to stay in memory.
    The question and attached documents are the debate's own; ``toggles``
    and ``context`` default to the start's.
    """
    async with _claimed(session_id, force) as claim:
        if claim.refusal:
            yield claim.refusal
            return
        session = claim.session
        done = await debate_rounds(graph_app, session)
        from app.services.chat import check_message

        try:
            if not done:
                raise DebateRefused("This debate has no rounds yet; start it first.")
            if rounds < 1:
                raise DebateRefused("rounds must be at least 1.")
            start = _rounds_run(done)
            allowed = _rounds_allowed(start, rounds)
            toggles, context = _run_settings(session, toggles, context)
            for message in inject:
                check_message(message)
        except ValueError as e:
            yield _error(session_id, str(e))
            return
        claim.ran()
        previous = {m: replies[-1] for m, replies in done.items() if replies}
        control = control or DebateControl()
        for message in inject:
            if message.strip():
                control.inject(message.strip())

        question = await current_question(graph_app, session)
        yield _created(session, question["prompt"])
        async for event in _run_rounds(
            graph_app, session, question["prompt"], toggles, await _debate_documents(graph_app, session),
            control, context,
            start_round=start, rounds=allowed, previous=previous, question_round=question["round"],
        ):
            if event.get("type") == "debate_session_status" and event.get("status") == "completed":
                claim.completed()
            yield event


class _Claim:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.session: Optional[dict[str, Any]] = None
        self.prior_status: Optional[str] = None
        self.refusal: Optional[dict[str, Any]] = None
        self.started = False
        self.finished = False

    def ran(self) -> None:
        self.started = True

    def completed(self) -> None:
        self.finished = True


# The sessions this process holds a claim on, so a process that is ending
# before its runs could settle (an MCP server its client stopped) can
# settle them on the way out: settle_held_claims.
_HELD: dict[str, "_Claim"] = {}


def _settled_status(claim: "_Claim") -> str:
    return "interrupted" if claim.started else (claim.prior_status or "pending")


def settle_held_claims() -> list[str]:
    """Mark every session this process still holds as its run would have
    settled it (interrupted once rounds started). Blocking, for an
    entry point's exit hook; returns the sessions it settled."""
    settled = []
    for session_id, claim in list(_HELD.items()):
        if not claim.finished:
            db.update_debate_session(session_id, status=_settled_status(claim))
            settled.append(session_id)
        _HELD.pop(session_id, None)
    return settled


class _claimed:
    """Claim a session for one run and settle its status when the run ends:
    completed, interrupted if rounds started but didn't finish (a stop, a
    server shutdown, a cancelled CLI or MCP call, an error), or back to what
    it was if nothing ran. A closed socket is none of these: the server's
    run registry keeps the run going."""

    def __init__(self, session_id: str, force: bool):
        self.claim = _Claim(session_id)
        self.force = force

    async def __aenter__(self) -> _Claim:
        claim = self.claim
        session = await asyncio.to_thread(db.get_debate_session, claim.session_id)
        if not session:
            claim.refusal = {"type": "error", "message": f"Session {claim.session_id} not found"}
            return claim
        claim.prior_status = session.get("status")
        if not await asyncio.to_thread(db.claim_debate_session, claim.session_id, self.force):
            claim.refusal = _error(
                claim.session_id,
                f"Debate {claim.session_id} is running in another client (the web UI or another command). "
                "Continue it once that run stops, or force it if that run is gone.",
            )
            claim.prior_status = None
            return claim
        claim.session = {**session, "status": "running"}
        _HELD[claim.session_id] = claim
        return claim

    async def __aexit__(self, *exc) -> None:
        claim = self.claim
        if claim.session is None or claim.finished:
            _HELD.pop(claim.session_id, None)
            return
        # Shielded: this runs while the run is being cancelled.
        await asyncio.shield(asyncio.to_thread(db.update_debate_session, claim.session_id, status=_settled_status(claim)))
        _HELD.pop(claim.session_id, None)


def _error(session_id: str, message: str) -> dict[str, Any]:
    return {"type": "error", "session_id": session_id, "message": message}


def _created(session: Mapping[str, Any], question: str) -> dict[str, Any]:
    return {
        "type": "debate_session_created",
        "session_id": session["session_id"],
        "participants": _participants(session),
        "thread_ids": session["thread_ids"],
        # What these rounds answer: a client attaching mid-run reads it.
        "question": question,
    }


def _participants(session: Mapping[str, Any]) -> list[str]:
    # Sessions stored before duplicates were rejected may list a model twice;
    # it has one sub-thread, so it debates once.
    return list(dict.fromkeys(session["participants"]))


def _rounds_run(done: Mapping[str, Sequence[str]]) -> int:
    return max((len(replies) for replies in done.values()), default=0)


def _rounds_allowed(start: int, wanted: int) -> int:
    """How many of ``wanted`` rounds may run after ``start``: a session runs
    at most MAX_ROUNDS in all, however many calls it takes, since the round
    cap is what bounds one session's spend."""
    left = MAX_ROUNDS - start
    if left <= 0:
        raise DebateRefused(f"This debate has run {start} rounds, the limit of {MAX_ROUNDS}; start a new one.")
    return max(1, min(wanted, left))


def stored_context(session_id: str, **named) -> Optional[ContextSettings]:
    """The debate's stored settings with the ones a call names (not None)
    over them, for a continue, redirect or synthesis that changes one
    setting and keeps the rest; None when it names none (the stored ones
    then apply as they are)."""
    named = {k: v for k, v in named.items() if v is not None}
    if not named:
        return None
    session = db.get_debate_session(session_id) or {}
    return ContextSettings.from_frame({**(session.get("settings") or {}), **named})


def _run_settings(session: Mapping[str, Any], toggles, context):
    """The run's toggles and context: as given, else the start's (stored)."""
    stored = session.get("settings") or {}
    if toggles is None:
        toggles = dict(stored.get("toggles") or {})
    if context is None:
        context = ContextSettings.from_frame(stored) if stored else DEFAULT_CONTEXT
    if context.angle:
        raise DebateRefused(
            "A debate takes no angle: give participants sides or a devil's advocate instead (stance)."
        )
    return toggles, context


async def _debate_documents(graph_app, session: Mapping[str, Any]) -> list[str]:
    """The attached documents a debate's rounds name (stored for the parent)."""
    for model_id in session["participants"]:
        thread_id = session["thread_ids"].get(model_id)
        if not thread_id:
            continue
        state = await graph_app.aget_state(thread_config(thread_id))
        names = (state.values or {}).get("attached_documents") if state else None
        if names:
            return list(names)
    return []


async def _run_rounds(
    graph_app,
    session: dict[str, Any],
    prompt: str,
    toggles: dict[str, Any],
    document_names: Sequence[str],
    control: DebateControl,
    context: ContextSettings,
    *,
    start_round: int,
    rounds: int,
    previous: dict[str, str],
    question_round: int = 0,
) -> AsyncGenerator[dict[str, Any], None]:
    """Rounds ``start_round`` to ``start_round + rounds - 1``, then the
    auto-synthesis if configured; ``previous`` is the round before
    ``start_round`` (empty for a question's first round,
    ``question_round``)."""
    session_id = session["session_id"]
    participants = _participants(session)
    thread_ids = session["thread_ids"]
    peers = session_peers(session)
    convergence = build_convergence_check(session["termination_policy"], peers=peers)
    parent_thread_id = session["parent_thread_id"]

    # Track per-model responses per round for convergence detection
    prev_round_responses: dict[str, str] = dict(previous)
    curr_round_responses: dict[str, str] = {}
    single_answer = False

    for round_num in range(start_round, start_round + rounds):
        if control.paused:
            await asyncio.to_thread(db.update_debate_session, session_id, status="paused")
            yield {"type": "debate_session_status", "session_id": session_id, "status": "paused"}
            await control.resumed.wait()
            await asyncio.to_thread(db.update_debate_session, session_id, status="running")
            yield {"type": "debate_session_status", "session_id": session_id, "status": "running"}

        await asyncio.to_thread(db.update_debate_session, session_id, current_round=round_num, status="running")
        # The stance's mode says what a question's first round is (an opening
        # case with assigned sides), for the round's heading.
        yield {"type": "debate_round_start", "session_id": session_id, "round": round_num,
               "stance": session_stance(session).mode}

        curr_round_responses = {}
        injected = control.take_injected()
        for message in injected:
            await asyncio.to_thread(db.append_debate_entry, session_id, "injected", {"round": round_num, "message": message})

        model_prompts = _build_round_prompts(
            round_num=round_num,
            prompt=prompt,
            participants=participants,
            prev_round_responses=prev_round_responses,
            peers=peers,
            injected=injected,
            question_round=question_round,
            stance=session_stance(session),
        )

        # Stream all models concurrently
        async for event in _stream_round(
            graph_app=graph_app,
            round_num=round_num,
            session_id=session_id,
            participants=participants,
            thread_ids=thread_ids,
            model_prompts=model_prompts,
            toggles=toggles,
            document_names=document_names,
            document_thread_id=parent_thread_id,
            curr_round_responses=curr_round_responses,
            context=context,
            deliberation=round_num > question_round and peers.names_in_history,
        ):
            yield event

        answered = [m for m in participants if curr_round_responses.get(m)]
        if round_num == question_round and len(answered) < 2:
            # One answer has nothing to debate: later rounds would only have
            # that model answer itself, and a map of one position maps nothing.
            failed = [m for m in participants if m not in answered]
            yield {"type": "debate_round_end", "session_id": session_id, "round": round_num}
            if start_round + rounds > round_num + 1 or session.get("auto_synthesize"):
                yield _error(session_id, f"Only {len(answered)} participant(s) answered ({', '.join(failed)} failed), "
                                         "so the debate stops here. Fix the failing model and continue the debate.")
            single_answer = True
            break

        # Check stopping conditions after a question's first round (need a
        # prior round to compare). Done before the round_end event so a
        # single event can carry the score — emitting two made the client
        # refetch the tree twice.
        verdict = None
        if convergence and round_num > question_round and prev_round_responses:
            verdict = await convergence.evaluate(prev_round_responses, curr_round_responses)
        score = verdict.score if verdict else None

        round_end: dict[str, Any] = {
            "type": "debate_round_end",
            "session_id": session_id,
            "round": round_num,
        }
        if verdict is not None:
            round_end["verdict"] = {"method": verdict.method, "reached": verdict.converged,
                                    "score": verdict.score, "reason": verdict.reason}
        if verdict is not None and verdict.calls:
            day = utc_day()
            round_end["judge_usage"] = usage_summary(verdict.calls, day=day)
            await asyncio.to_thread(db.record_judge_calls, session_id, round_num, day, list(verdict.calls))
        if score is not None:
            round_end["convergence_score"] = score
            await asyncio.to_thread(db.record_round_score, session_id, round_num, score)
        yield round_end

        # Promote before the convergence break, otherwise synthesis would run
        # on the second-to-last round's answers.
        prev_round_responses = dict(curr_round_responses)

        if verdict and verdict.converged:
            yield {
                "type": "debate_converged",
                "session_id": session_id,
                "round": round_num,
                "score": verdict.score,
                "reason": verdict.reason,
                "method": verdict.method,
            }
            break

    unused = control.take_injected()
    if unused:
        yield _error(session_id, "The debate ended before your injected message could be used: " + " / ".join(unused))

    # Auto-synthesize if configured
    if session.get("auto_synthesize") and not single_answer:
        async for event in _stream_synthesis(
            graph_app=graph_app,
            session_id=session_id,
            session={**session, "synthesizer_model": db.session_synthesizer(session)},
            prompt=prompt,
            rounds=await debate_rounds(graph_app, session),
            toggles=toggles,
            context=context,
        ):
            yield event

    await asyncio.to_thread(db.update_debate_session, session_id, status="completed")
    yield {"type": "debate_session_status", "session_id": session_id, "status": "completed"}


# ─── Round helpers ───────────────────────────────────────────────────────────


async def seed_from_parent(
    graph_app,
    parent_thread_id: str,
    checkpoint_id: str,
    sub_thread_ids: list[str],
) -> int:
    """Give each empty sub-thread the parent conversation as it stood at
    ``checkpoint_id``; returns how many messages were copied.

    A debate started from a node of a conversation is about that
    conversation. The checkpoint id belongs to the parent thread, so running
    round 0 "from" it on a sub-thread found nothing there and the models saw
    only the debate prompt. A sub-thread that already has history (a start
    frame sent again) is left alone.
    """
    parent = await graph_app.aget_state(thread_config(parent_thread_id, checkpoint_id))
    messages = list((parent.values or {}).get("messages", [])) if parent else []
    if not messages:
        return 0
    for thread_id in sub_thread_ids:
        head = await graph_app.aget_state(thread_config(thread_id))
        if head and head.values:
            continue
        await seed_thread(graph_app, thread_id, {"messages": messages})
    return len(messages)


def _build_round_prompts(
    round_num: int,
    prompt: str,
    participants: list[str],
    prev_round_responses: dict[str, str],
    peers: PeerPresentation,
    injected: Optional[list[str]] = None,
    question_round: int = 0,
    stance: Stance = OPEN,
) -> dict[str, str]:
    """A question's first round (``question_round``: 0, or where a redirect
    started): the question, with the model's assigned side if it has one.
    Later rounds: each model sees all peers' previous responses, labelled and
    ordered by `peers` (with their public stance notes), and the stance's
    closing instruction.

    Messages the user injected since the last round are appended to every prompt.
    """
    prompts = _base_round_prompts(round_num, prompt, participants, prev_round_responses, peers, question_round, stance)
    if injected:
        note = "\n\n".join(injected)
        prompts = {
            m: f"{p}\n\nThe user has added this to the debate; take it into account:\n{note}"
            for m, p in prompts.items()
        }
    return prompts


def _base_round_prompts(
    round_num: int,
    prompt: str,
    participants: list[str],
    prev_round_responses: dict[str, str],
    peers: PeerPresentation,
    question_round: int = 0,
    stance: Stance = OPEN,
) -> dict[str, str]:
    if round_num == question_round or not prev_round_responses:
        return {m: f"{prompt}\n\n{brief}" if (brief := stance.first_round(m)) else prompt for m in participants}

    def shown(peer: str) -> str:
        note = stance.public_note(peer)
        return f"{peers.label(peer)} — {note}" if note else peers.label(peer)

    # One order per round, shared by every participant's prompt.
    listed = peers.order(list(prev_round_responses), round_num)
    prompts: dict[str, str] = {}
    for model_id in participants:
        peer_context = "\n\n".join(
            f"[{shown(peer)}]:\n{prev_round_responses[peer]}"
            for peer in listed
            if peer != model_id
        )
        closing = stance.closing(model_id, peers.introduce(model_id)) or (
            f"{peers.introduce(model_id)} Critically analyze the other models' arguments. "
            "Where do you agree? Where do you disagree? What are they missing? "
            "State your position now. If it changed, name the argument or evidence that "
            "changed it; agreement alone, or how many models hold a view, is not a reason."
        )
        prompts[model_id] = (
            f"Original question: {prompt}\n\n"
            f"Other models' previous responses:\n{peer_context}\n\n"
            f"{closing}"
        )
    return prompts


async def _stream_round(
    graph_app,
    round_num: int,
    session_id: str,
    participants: list[str],
    thread_ids: dict[str, str],
    model_prompts: dict[str, str],
    toggles: dict[str, Any],
    curr_round_responses: dict[str, str],
    context: ContextSettings = DEFAULT_CONTEXT,
    document_names: Sequence[str] = (),
    document_thread_id: Optional[str] = None,
    deliberation: bool = False,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream all models for one round concurrently, interleaving their tokens.

    Each participant's turn is chat.stream_turn on its own sub-thread, from
    that thread's head (the seeded conversation, or the last round).
    `document_names` are attached documents already stored for
    `document_thread_id` (the parent thread). `deliberation` runs the graph's
    deliberation mode, which shows each earlier turn tagged with its model id."""
    from app.services.chat import stream_turn

    queue: asyncio.Queue = asyncio.Queue()
    configurable = {DOCUMENT_THREAD_CONFIG_KEY: document_thread_id} if document_thread_id else None

    async def _model_producer(model_id: str):
        buffer = ""
        drafted = False
        try:
            await queue.put({"type": "stream_start", "model": model_id, "session_id": session_id, "round": round_num})
            end = None
            async with asyncio.timeout(model_timeout(context)):
                async for event in stream_turn(
                    graph_app,
                    thread_ids[model_id],
                    None,
                    message=model_prompts[model_id],
                    model=model_id,
                    toggles=toggles,
                    document_names=document_names,
                    is_deliberation=deliberation,
                    context=context,
                    configurable=configurable,
                    with_path=False,
                ):
                    if event["type"] == "token":
                        buffer += event["token"]
                        await queue.put({"type": "stream_token", "token": event["token"], "model": model_id,
                                         "session_id": session_id})
                    elif event["type"] == "drafted":
                        drafted = True
                    elif event["type"] == "end":
                        end = event
            # The stored reply, which exists even for a model that doesn't stream.
            reply = (end or {}).get("content") or buffer
            left_out = incomplete_warning({**(end or {}), "model": model_id})
            await queue.put({
                "type": "stream_end", "model": model_id, "session_id": session_id, "round": round_num,
                "checkpoint_id": (end or {}).get("checkpoint_id", ""), "content": reply,
                # What degraded the reply without failing it (a summary that
                # failed, a reasoning effort the model doesn't take), or cut it off.
                "notices": [*((end or {}).get("notices") or []), *([left_out] if left_out else [])],
                # Time, tokens and cost of the reply and the calls made for it.
                "metrics": (end or {}).get("metrics"),
            })
            curr_round_responses[model_id] = reply
        except TimeoutError:
            if drafted and buffer:
                # The answer is complete; only the post-draft bookkeeping ran long.
                # No end event, so no metrics: unknown, not zero.
                await queue.put({"type": "stream_end", "model": model_id, "session_id": session_id,
                                 "round": round_num, "checkpoint_id": "", "content": buffer, "metrics": None})
                curr_round_responses[model_id] = buffer
            else:
                await queue.put({"type": "error", "model": model_id, "session_id": session_id, "round": round_num,
                                 "message": f"{model_id} timed out after {model_timeout(context)}s"})
                curr_round_responses[model_id] = ""
        except Exception as e:
            await queue.put({"type": "error", "model": model_id, "session_id": session_id, "round": round_num,
                             "message": str(e)})
            curr_round_responses[model_id] = ""
        finally:
            await queue.put({"type": "__done__", "model": model_id})

    # One producer per model, and the round ends when every producer has
    # reported done. Counting done events per producer (not distinct model
    # ids) keeps a repeated model from leaving the round waiting forever.
    tasks = [asyncio.create_task(_model_producer(m)) for m in dict.fromkeys(participants)]
    pending = len(tasks)

    try:
        while pending:
            event = await queue.get()
            if event["type"] == "__done__":
                pending -= 1
            else:
                yield event
    finally:
        # On a stop or a cancelled call the consumer is cancelled at queue.get(); without
        # this the producers kept streaming and billing until their timeout.
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# ─── Synthesis ───────────────────────────────────────────────────────────────


async def _debate_messages(graph_app, thread_id: str) -> list:
    """What was said on a sub-thread: its head's messages after any seeded
    parent conversation, which is context the debate started from."""
    state = await graph_app.aget_state(thread_config(thread_id))
    msgs = state.values.get("messages", []) if state and state.values else []
    return msgs[await seeded_message_count(graph_app, thread_id):]


async def _read_lane(graph_app, thread_id: str, attempts: int = 3) -> list:
    """A lane's messages. A read can fail while a cancelled run is still
    being stopped (e.g. right after a reload); it is retried briefly, then
    the error propagates. Skipping the lane left a transcript with the
    question but none of that participant's rounds, and an argument map
    written then silently left the participant out."""
    for attempt in range(attempts):
        try:
            return await _debate_messages(graph_app, thread_id)
        except Exception:
            if attempt == attempts - 1:
                raise
            log.warning(f"[Debate] reading {thread_id} failed; retrying")
            await asyncio.sleep(0.2 * (attempt + 1))
    return []


async def debate_rounds(graph_app, session: Mapping[str, Any]) -> dict[str, list[str]]:
    """Each participant's replies, round by round, read from its sub-thread.

    Every round begins with a prompt (a human message); the last reply after
    it is that round's answer, "" when the model failed that round, so a
    failure doesn't shift later rounds. A participant that never replied has
    no entry, even when its sub-thread was seeded with a conversation that
    ends on someone's answer.
    """
    rounds: dict[str, list[str]] = {}
    for model_id, replies in (await _lane_replies(graph_app, session)).items():
        texts = [extract_text(m.content) if m is not None else "" for m in replies]
        if any(texts):
            rounds[model_id] = texts
    return rounds


async def debate_round_metrics(graph_app, session: Mapping[str, Any]) -> dict[str, list[Optional[dict]]]:
    """Each participant's reply metrics, round by round (``debate_rounds``'
    walk): None for a round it failed or a reply that recorded none."""
    out: dict[str, list[Optional[dict]]] = {}
    for model_id, replies in (await _lane_replies(graph_app, session)).items():
        day = await _lane_day(graph_app, session["thread_ids"][model_id])
        out[model_id] = [message_metrics(m, day=day) if m is not None else None for m in replies]
    return out


async def _lane_replies(graph_app, session: Mapping[str, Any]) -> dict[str, list[Optional[AIMessage]]]:
    """Each participant's last reply after every round prompt, None where
    the round has none."""
    lanes: dict[str, list[Optional[AIMessage]]] = {}
    for model_id in session["participants"]:
        thread_id = session["thread_ids"].get(model_id)
        if not thread_id:
            continue
        replies: list[Optional[AIMessage]] = []
        for m in await _read_lane(graph_app, thread_id):
            kind = getattr(m, "type", "")
            if kind == "human":
                replies.append(None)
            elif kind == "ai" and replies:
                replies[-1] = m
        lanes[model_id] = replies
    return lanes


async def _lane_day(graph_app, thread_id: str) -> Optional[str]:
    """The day a lane was last written, which its replies are priced on."""
    return snapshot_day(await graph_app.aget_state(thread_config(thread_id)))


async def debate_questions(graph_app, session: Mapping[str, Any]) -> list[dict[str, Any]]:
    """[{round, prompt}]: the question each stretch of rounds answered, in
    order (a redirect starts a new one). Sessions stored before questions
    were kept have their first one recovered from the lanes."""
    questions = sorted(session.get("questions") or [], key=lambda q: q["round"])
    if not questions or questions[0]["round"] > 0:
        first = await _first_prompt(graph_app, session)
        if first or not questions:
            questions = [{"round": 0, "prompt": first}, *questions]
    return questions


async def current_question(graph_app, session: Mapping[str, Any]) -> dict[str, Any]:
    """The question the latest rounds answer: {round, prompt}."""
    return (await debate_questions(graph_app, session))[-1]


def _question_at(questions: Sequence[Mapping[str, Any]], round_num: int) -> Mapping[str, Any]:
    return next((q for q in reversed(questions) if q["round"] <= round_num), questions[0])


def _participant_record(
    replies: Sequence[str], questions: Sequence[Mapping[str, Any]] = (), first: str = "independent answer"
) -> str:
    """One participant's debate as the synthesizer reads it. A round that
    starts a new question (a redirect) says so; ``first`` is what a
    question's first round was (the stance's ``first_round_label``)."""
    starts = {q["round"]: q["prompt"] for q in questions if q["round"] > 0}
    parts = []
    for i, text in enumerate(replies):
        if i in starts:
            heading = f"Round {i + 1} ({first} to a new question: {starts[i]})"
        else:
            heading = f"Round {i + 1}{f' ({first})' if i == 0 else ''}"
        parts.append(f"{heading}:\n{text or '(no answer this round)'}")
    return "\n\n".join(parts)


async def _first_prompt(graph_app, session: Mapping[str, Any]) -> str:
    """The round-0 prompt as the lanes recorded it: the first message of
    each participant's debate."""
    for model_id in session["participants"]:
        thread_id = session["thread_ids"].get(model_id)
        if not thread_id:
            continue
        msgs = await _debate_messages(graph_app, thread_id)
        first = next((m for m in msgs if getattr(m, "type", "") == "human"), None)
        if first is not None:
            return extract_text(first.content)
    return ""


# ─── Reading a debate ────────────────────────────────────────────────────────


def session_view(session: Mapping[str, Any]) -> dict[str, Any]:
    """A session as clients read it: no internal lane ids, the question, the
    rounds run (1-based count) and a timezone-aware creation time."""
    questions = sorted(session.get("questions") or [], key=lambda q: q["round"])
    created = session.get("created_at")
    if isinstance(created, str) and created and "T" not in created:
        created = created.replace(" ", "T") + "+00:00"  # SQLite CURRENT_TIMESTAMP is UTC
    return {
        "session_id": session["session_id"],
        "thread_id": session["parent_thread_id"],
        "parent_thread_id": session["parent_thread_id"],
        "question": questions[-1]["prompt"] if questions else None,
        "questions": questions,
        "participants": session["participants"],
        "labels": peer_legend(session),
        "status": session.get("status"),
        "current_round": session.get("current_round"),
        "termination_policy": session["termination_policy"],
        "auto_synthesize": session.get("auto_synthesize"),
        "synthesizer_model": db.session_synthesizer(dict(session)),
        "peer_labels": session.get("peer_labels"),
        "parent_checkpoint_id": session.get("parent_checkpoint_id"),
        "round_scores": session.get("round_scores") or {},
        "stance": session_stance(session).describe(),
        "stance_notes": stance_notes(session),
        "created_at": created,
        "warnings": role_warnings(session),
    }


async def debate_transcript(graph_app, session_id: str) -> dict[str, Any]:
    """Everything a debate said, aligned by round: {session, question,
    labels, rounds: [{round, question, responses, errors, score}],
    synthesis: {model, content} | None, injected: [{round, message}]}.

    A participant that failed a round has an ``errors`` entry for it, so
    later rounds keep their numbers. Raises ValueError for an unknown session."""
    session = db.get_debate_session(session_id)
    if not session:
        raise ValueError(f"Debate session {session_id} not found.")
    replies = await debate_rounds(graph_app, session)
    reply_metrics = await debate_round_metrics(graph_app, session)
    questions = await debate_questions(graph_app, session)
    scores = session.get("round_scores") or {}
    judged = session.get("judge_calls") or {}
    rounds = []
    for i in range(_rounds_run(replies)):
        responses = {m: r[i] for m, r in replies.items() if i < len(r) and r[i]}
        judge = judged.get(str(i)) or {}
        rounds.append({
            "round": i,
            "question": _question_at(questions, i)["prompt"],
            "responses": responses,
            "metrics": {m: reply_metrics.get(m, [])[i] if i < len(reply_metrics.get(m, [])) else None
                        for m in responses},
            "errors": {m: "no answer this round" for m in _participants(session) if m not in responses},
            "score": scores.get(str(i)),
            "judge_usage": usage_summary(judge.get("calls") or [], day=judge.get("day")),
        })
    synthesis = await synthesis_text(graph_app, session)
    synthesis_metrics = await _synthesis_metrics(graph_app, session) if synthesis else None
    total = rounds_total(rounds, synthesis_metrics)
    return {
        "session": session_view(session),
        "question": questions[-1]["prompt"],
        "labels": peer_legend(session),
        "rounds": rounds,
        "synthesis": {"model": db.session_synthesizer(session), "model_name": display_name(db.session_synthesizer(session)),
                      "content": synthesis, "metrics": synthesis_metrics} if synthesis else None,
        "injected": session.get("injected") or [],
        # Every completed call of the debate: replies, the calls made for
        # them, the agreement judge and the synthesis.
        "total": total,
    }


# ─── Continuing the conversation ─────────────────────────────────────────────


def debate_record_text(
    session: Mapping[str, Any],
    rounds: Mapping[str, Sequence[str]],
    synthesis: str = "",
    questions: Sequence[Mapping[str, Any]] = (),
) -> str:
    """The whole debate as one message: every round of every participant
    under the label the models used, which model that label was, each
    question it answered, and the synthesis if one was written."""
    peers = session_peers(session)
    stance = session_stance(session)
    records = {m: _participant_record(replies, questions, stance.first_round_label) for m, replies in rounds.items()}
    who = ", ".join(
        noted(stance, f"{peers.label(m)} = {display_name(m)}" if peers.label(m) != m else display_name(m), m)
        for m in sorted(rounds, key=peers.label)
    )
    n_rounds = max((len(r) for r in rounds.values()), default=0)
    parts = [f"A debate between {who} ({n_rounds} rounds)."]
    if stance.mode == "sides":
        parts.append("The sides were assigned: what a participant argued is not what it believes.")
    if len(questions) > 1:
        parts.append("Questions: " + "; ".join(f"from round {q['round'] + 1}: {q['prompt']}" for q in questions))
    parts += [f"[{label}]:\n{record}" for label, record in labelled(peers, records)]
    if synthesis:
        parts.append(f"Synthesis by {display_name(db.session_synthesizer(dict(session)))}:\n{synthesis}")
    return "\n\n".join(parts)


async def debate_tree(graph_app, session: Mapping[str, Any]) -> dict[str, Any]:
    """The debate as one React Flow graph: a lane per participant, the shared
    question, the synthesis (tree.build_debate_tree)."""
    from app.services.tree import build_debate_tree, load_thread_states

    thread_ids = session["thread_ids"]

    async def lane(model_id: str):
        tid = thread_ids.get(model_id)
        return model_id, (await load_thread_states(graph_app, tid) if tid else [])

    # Every lane plus the synthesis thread, one saver pass each, in parallel.
    lanes, synthesis_states = await asyncio.gather(
        asyncio.gather(*[lane(m) for m in session["participants"]]),
        load_thread_states(graph_app, db.synthesis_thread_id(dict(session))),
    )
    tree = build_debate_tree(
        session=dict(session),
        all_thread_states={m: states for m, states in lanes if states},
        synthesis_states=synthesis_states,
        peer_labels=peer_legend(session),
    )
    notes = stance_notes(session)
    for lane_entry in tree.get("lanes", []):
        lane_entry["stance_note"] = notes.get(lane_entry["model_id"])
    tree["session_metadata"]["stance"] = session_stance(session).mode
    return tree


def rounds_total(rounds: Sequence[Mapping[str, Any]], synthesis_metrics: Optional[dict] = None) -> Optional[dict]:
    """Rounds' cost together (each round's ``metrics`` by model and
    ``judge_usage``) with the synthesis: what a debate, or one call that
    ran some of its rounds, cost."""
    return turn_total([*(m for r in rounds for m in (r.get("metrics") or {}).values()), synthesis_metrics],
                      extra=[r.get("judge_usage") for r in rounds])


async def _synthesis_metrics(graph_app, session: Mapping[str, Any]) -> Optional[dict]:
    state = await graph_app.aget_state(thread_config(db.synthesis_thread_id(dict(session))))
    msgs = (state.values or {}).get("messages", []) if state else []
    last = msgs[-1] if msgs else None
    return message_metrics(last, day=snapshot_day(state)) if last is not None and last.type == "ai" else None


async def synthesis_text(graph_app, session: Mapping[str, Any]) -> str:
    """The debate's latest synthesis (argument map), "" if none was written."""
    state = await graph_app.aget_state(thread_config(db.synthesis_thread_id(dict(session))))
    msgs = (state.values or {}).get("messages", []) if state else []
    last = msgs[-1] if msgs else None
    return extract_text(last.content) if last is not None and last.type == "ai" else ""


# Which state of the debate a record on the parent thread wrote down.
DEBATE_RECORD_VERSION_KEY = "crucible_debate_version"


async def continue_from_debate(graph_app, session_id: str) -> str:
    """The parent-thread checkpoint a chat turn after this debate forks from.

    A debate writes only to its sub-threads, so a turn sent on the parent
    after it used to see nothing of it ("I don't see any arguments above")
    while the screen showed the whole debate. The first such turn writes the
    debate onto the parent, as the question and one message recording every
    round and the synthesis, from the checkpoint the debate started at.
    Later turns reuse that record while the debate is unchanged; once it has
    run more rounds or a new synthesis, a new record is written.
    """
    session = db.get_debate_session(session_id)
    if not session:
        raise ValueError(f"Session {session_id} not found")
    parent_thread_id = session["parent_thread_id"]
    questions = await debate_questions(graph_app, session)
    rounds = await debate_rounds(graph_app, session)
    synthesis = await synthesis_text(graph_app, session)
    version = f"{_rounds_run(rounds)}:{len(questions)}:{hashlib.sha1(synthesis.encode()).hexdigest()[:12]}"
    marker = {DEBATE_RECORD_KEY: session_id, DEBATE_RECORD_VERSION_KEY: version}
    async for snapshot in graph_app.aget_state_history(thread_config(parent_thread_id), filter=marker, limit=1):
        return snapshot.config["configurable"]["checkpoint_id"]

    config = thread_config(parent_thread_id, session.get("parent_checkpoint_id"))
    config["metadata"] = dict(marker)
    # Written as the graph's last node, so the next run starts a fresh turn.
    asked = await graph_app.aupdate_state(
        config, {"messages": [HumanMessage(content=questions[-1]["prompt"])]}, as_node="synthesis"
    )
    asked["metadata"] = dict(marker)
    recorded = await graph_app.aupdate_state(
        asked,
        {
            "messages": [
                AIMessage(
                    content=debate_record_text(session, rounds, synthesis, questions),
                    additional_kwargs={DEBATE_RECORD_KEY: session_id},
                )
            ],
            "active_peer": None,
        },
        as_node="synthesis",
    )
    return recorded["configurable"]["checkpoint_id"]


async def synthesize_session(
    graph_app,
    session_id: str,
    prompt: str = "",
    synthesizer: Optional[str] = None,
    toggles: Optional[dict[str, Any]] = None,
    context: Optional[ContextSettings] = None,
    known_models: Container[str] = MODEL_REGISTRY,
    *,
    force: bool = False,
) -> AsyncGenerator[dict[str, Any], None]:
    """Map the arguments of a debate, from every round. Refused while another
    client runs the debate (unless ``force``); leaves it completed."""
    async with _claimed(session_id, force) as claim:
        if claim.refusal:
            yield claim.refusal
            return
        session = claim.session
        model = synthesizer or db.session_synthesizer(session)
        if model not in known_models:
            yield _error(session_id, f"Unknown models: {model}")
            return
        claim.ran()
        toggles, context = _run_settings(session, toggles, context)
        if not prompt:
            prompt = (await current_question(graph_app, session))["prompt"]
        async for event in _stream_synthesis(
            graph_app=graph_app,
            session_id=session_id,
            session={**session, "synthesizer_model": model},
            prompt=prompt,
            rounds=await debate_rounds(graph_app, session),
            toggles=toggles,
            context=context,
        ):
            yield event
        # Stored so readers of the session (the tree's colour, the restored
        # transcript) name the model that wrote this synthesis.
        await asyncio.to_thread(db.update_debate_session, session_id, synthesizer_model=model, status="completed")
        claim.completed()
        yield {"type": "debate_session_status", "session_id": session_id, "status": "completed"}


async def _stream_synthesis(
    graph_app,
    session_id: str,
    session: dict[str, Any],
    prompt: str,
    rounds: Mapping[str, Sequence[str]],
    toggles: dict[str, Any],
    context: ContextSettings = DEFAULT_CONTEXT,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream the debate's argument map. `rounds` is each participant's
    replies by round (debate_rounds): changes of position can only be traced
    from every round, not from the final one.

    ``debate_synthesis_end`` always comes, with ``error`` set when the
    synthesizer failed or ran out of time (``content`` is then what arrived,
    possibly nothing): a cut-off map must not read as a complete one."""
    from app.services.chat import stream_turn

    synthesizer = session["synthesizer_model"]
    synthesis_thread_id = db.synthesis_thread_id(session)
    yield {"type": "debate_synthesis_start", "session_id": session_id, "model": synthesizer}

    questions = await debate_questions(graph_app, session)
    stance = session_stance(session)
    peers = session_peers(session)
    records = {m: _participant_record(replies, questions, stance.first_round_label) for m, replies in rounds.items()}
    by_label = {peers.label(m): m for m in records}
    synthesis_prompt = build_synthesis_prompt(
        prompt, [(noted(stance, label, by_label[label]), text) for label, text in labelled(peers, records)], stance.framing
    )

    buffer = ""
    checkpoint_id = ""
    error = None
    metrics = None
    try:
        async with asyncio.timeout(model_timeout(context)):
            async for event in stream_turn(
                graph_app, synthesis_thread_id, None,
                message=synthesis_prompt, model=synthesizer,
                toggles={**toggles, "use_rag": False}, document_names=[],
                context=context, with_path=False,
            ):
                if event["type"] == "token":
                    buffer += event["token"]
                    yield {"type": "stream_token", "token": event["token"], "model": synthesizer, "session_id": session_id}
                elif event["type"] == "end":
                    checkpoint_id = event["checkpoint_id"]
                    buffer = event["content"] or buffer
                    metrics = event.get("metrics")
                    if event.get("incomplete"):
                        error = event["incomplete"]["message"]
    except TimeoutError:
        error = f"The synthesis timed out after {model_timeout(context)}s; what arrived is incomplete."
    except Exception as e:
        error = f"{synthesizer} failed to write the synthesis: {e}. Try another synthesizer."

    yield {
        "type": "debate_synthesis_end",
        "session_id": session_id,
        "model": synthesizer,
        "checkpoint_id": checkpoint_id,
        "content": buffer,
        "error": error,
        "metrics": metrics,
        "synthesis_thread_id": synthesis_thread_id,
    }
