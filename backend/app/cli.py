"""
The Crucible CLI — Multi-Model Reasoning Engine.

Usage:
    crucible chat "prompt" -m gpt-6.2-sol              # --from <checkpoint> branches, --deliberate reviews
    crucible arena "prompt" -m gpt-6.2-sol -m claude-sonnet-5-6
    crucible debate "topic" -m gpt-6.2-sol -m claude-sonnet-5-6 --rounds 3
    crucible debates list                          # show / continue / redirect / delete a debate
    crucible synthesize --thread <id>              # or --answers <checkpoint>…, or --debate <session_id>
    crucible threads | tree -t <id> | messages -t <id> | search -t <id> "text"
    crucible diff -t <id> <checkpoint_a> <checkpoint_b>   # what differs between two answers
    crucible delete-branch -t <id> <checkpoint>
    crucible upload -t <id> notes.pdf              # read by --rag
    crucible keys | models

Everything the web UI does to a conversation is a command here (the
parity table in tests/test_parity.py keeps it that way). Every command that
produces results takes ``--format json`` for scripting: the JSON document is
the only thing written to stdout, and failures exit non-zero with the message
on stderr.
"""

import asyncio
import json
import os
import sys
from dataclasses import replace
from typing import Any, Dict, List, Optional
from uuid import uuid4

import typer
from rich.console import Console

from app.core.storage import current_storage, set_storage
from app.registry import DEFAULT_MODEL, family_of
from app.services.referee import default_synthesizer

app = typer.Typer(
    name="crucible",
    help="The Crucible — Multi-Model Reasoning Engine",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
debates_app = typer.Typer(help="List, read, continue, redirect or delete debates.", no_args_is_help=True)
app.add_typer(debates_app, name="debates")
chatgpt_app = typer.Typer(help="Let OpenAI answers use your ChatGPT plan instead of the API key.", no_args_is_help=True)
app.add_typer(chatgpt_app, name="chatgpt")
antigravity_app = typer.Typer(help="Let Gemini answers use your Google AI plan, through Google's Antigravity CLI.", no_args_is_help=True)
app.add_typer(antigravity_app, name="antigravity")
grok_app = typer.Typer(help="Let Grok answers use your X subscription, through xAI's Grok Build CLI.", no_args_is_help=True)
app.add_typer(grok_app, name="grok")
cases_app = typer.Typer(help="Save a turn as a case, list, read or delete cases (replay one with `replay`).",
                        no_args_is_help=True)
app.add_typer(cases_app, name="cases")


@app.callback()
def _main(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show the backend's diagnostics ([INVOKE], [RAG], …) on stderr."),
):
    import logging

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(message)s")
    logging.getLogger("app").setLevel(logging.INFO if verbose else logging.WARNING)
    from app.core.storage import MissingData, Storage, has_storage

    try:
        _load_env()
        # The app's locations, unless whoever runs the CLI already chose (tests,
        # a program embedding it).
        if not has_storage():
            set_storage(Storage.from_env())
    except MissingData as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1)
    from app.services.caller import current_caller, enter_caller

    # Which project runs this command, recorded with every call it makes
    # (and required before any model call when CRUCIBLE_REQUIRE_CALLER is set).
    if current_caller() is None:
        enter_caller(os.environ)

console = Console()

FORMAT_HELP = "Output format: rich or json."


# ─── Shared Utilities ────────────────────────────────────────────


def _load_env():
    """Load backend/.env for API keys (none when run as a brunna service)."""
    from dotenv import load_dotenv

    from app.core.storage import env_file

    if path := env_file():
        load_dotenv(path)
    from app.services.caller import current_caller, enter_caller

    # backend/.env may set CRUCIBLE_CALLER or CRUCIBLE_REQUIRE_CALLER.
    if current_caller() is None:
        enter_caller(os.environ)


def _gen_thread_id(prefix: str = "cli") -> str:
    return f"{prefix}-{uuid4().hex[:8]}"


def _check_format(fmt: str) -> bool:
    if fmt not in ("rich", "json"):
        raise typer.BadParameter("must be 'rich' or 'json'", param_hint="--format")
    return fmt == "json"


def _fail(message: str, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps({"error": message}), err=True)
    else:
        from app.cli_display import print_error

        print_error(message)
    raise typer.Exit(1)


def _run(coro, as_json: bool):
    """asyncio.run with user-facing errors (bad model, missing thread) as exit 1.

    In JSON mode the graph's diagnostic prints go to stderr, so stdout carries
    only the JSON document.
    """
    from contextlib import nullcontext

    from app.services.arena import stdout_to_stderr

    try:
        with stdout_to_stderr() if as_json else nullcontext():
            return asyncio.run(coro)
    except ValueError as e:
        _fail(str(e), as_json)


def _emit_json(data: Dict[str, Any]) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _validate_models(models: Optional[List[str]], as_json: bool, author: Optional[str] = None) -> List[str]:
    from app.services.arena import resolve_panel

    try:
        return resolve_panel(models, author)
    except ValueError as e:
        _fail(str(e), as_json)
        return []  # unreachable


def _run_context(as_json: bool, summarizer: Optional[str] = None, system: Optional[str] = None,
                 effort: Optional[str] = None):
    """The run settings a command's options name, checked like a frame's."""
    from app.services.context import ContextSettings

    context = ContextSettings.from_frame({"summarizer": summarizer, "system_prompt": system, "reasoning_effort": effort})
    if problem := context.problem():
        _fail(problem, as_json)
    return context


def _debate_context(as_json: bool, session_id: str, summarizer=None, system=None, effort=None):
    """A stored debate's settings with the options given over them; None for none."""
    from app.services.debate import stored_context

    context = stored_context(session_id, summarizer=summarizer, system_prompt=system, reasoning_effort=effort)
    if context is not None and (problem := context.problem()):
        _fail(problem, as_json)
    return context


def _documents(paths: Optional[List[str]], as_json: bool) -> Dict[str, str]:
    """--attach files as a turn's documents ({filename: text})."""
    from app.services.uploads import read_documents

    try:
        return read_documents(paths)
    except ValueError as e:
        _fail(str(e), as_json)
        return {}  # unreachable


def _toggles(web_search: bool, rag: bool) -> Dict[str, bool]:
    return {"use_web_search": web_search, "use_rag": rag}


def _debate_thread(session_id: str, as_json: bool) -> str:
    """The thread a debate belongs to (where a turn after it goes)."""
    from app.core import database as db

    db.init_db()
    session = db.get_debate_session(session_id)
    if not session:
        _fail(f"Debate session {session_id} not found.", as_json)
    return session["parent_thread_id"]


# Options shared by the commands that run a turn. Factories, because every
# command needs its own option objects.
def _opt_from():
    return typer.Option(
        None, "--from", help="Checkpoint to branch from (ids are in `crucible tree`). "
        "To edit a message, branch from the checkpoint before it with the new text."
    )


def _opt_after_debate():
    return typer.Option(
        None, "--after-debate", help="Continue the thread from this finished debate (its rounds and synthesis become context)."
    )


def _opt_join_turn():
    return typer.Option(
        None, "--join-turn", help="Add the model(s) to an answered turn: its turn id, or one of its replies' "
        "checkpoints (both in `crucible tree --format json`). They answer that turn's own question, from where it "
        "was asked; its other models are not asked again. Takes no prompt."
    )


def _opt_attach():
    return typer.Option(None, "--attach", "-a", help="Attach a file (.pdf .txt .md .csv) to this turn; repeat for more.")


def _opt_rag():
    return typer.Option(False, "--rag", help="Search the files uploaded to this thread (`crucible upload`).")


def _opt_web():
    return typer.Option(False, "--web-search", "-w", help="Enable web search grounding.")


def _opt_summarizer():
    return typer.Option(
        None, "--summarizer", help="Model that summarizes long history. Default: the first of SUMMARIZER_MODELS with a key."
    )


def _opt_system():
    return typer.Option(
        None, "--system", help="System prompt sent to every model. Default: none (each model's own behaviour)."
    )


def _opt_effort(default_help: str = "each model's default"):
    return typer.Option(
        None, "--effort",
        help=f"How hard the answering models reason: low, medium, high or max (each model's highest). "
             f"Default: {default_help}. A model without that level answers at its default, with a notice.",
    )


def _opt_format():
    return typer.Option("rich", "--format", "-f", help=FORMAT_HELP)


def _parse_angles(angles: Optional[List[str]], models: List[str]) -> Dict[str, str]:
    """--angle MODEL=TEXT values as {model: angle}; refused (exit 2) for a
    malformed value or a model that isn't answering."""
    out: Dict[str, str] = {}
    for value in angles or []:
        model, sep, text = value.partition("=")
        model, text = model.strip(), text.strip()
        if not sep or not model or not text:
            raise typer.BadParameter(f"{value!r}: give it as MODEL=ANGLE, e.g. gpt-6.2-astra=security",
                                     param_hint="--angle")
        if model not in models:
            raise typer.BadParameter(f"{model} isn't one of this turn's models (-m)", param_hint="--angle")
        out[model] = text
    return out


def _opt_force():
    return typer.Option(
        False, "--force", help="Run even though the debate is marked running (left so by a backend that died)."
    )


# ─── CHAT / ARENA ────────────────────────────────────────────────


def _check_turn_options(as_json: bool, thread, from_checkpoint, after_debate, join_turn=None, *,
                        prompt=None, deliberate=False, attach=None) -> None:
    """Option combinations that can't work, refused before anything runs."""
    if from_checkpoint and not thread:
        raise typer.BadParameter("--from needs --thread (the checkpoint's thread)", param_hint="--from")
    if from_checkpoint and after_debate:
        raise typer.BadParameter("pass --from or --after-debate, not both", param_hint="--after-debate")
    if join_turn:
        if not thread:
            raise typer.BadParameter("--join-turn needs --thread (the turn's thread)", param_hint="--join-turn")
        if prompt:
            raise typer.BadParameter("--join-turn asks the turn's own question; pass no prompt", param_hint="--join-turn")
        if after_debate or deliberate or attach:
            raise typer.BadParameter(
                "--join-turn takes no --after-debate, --deliberate or --attach (the turn's own apply)",
                param_hint="--join-turn",
            )


@app.command()
def chat(
    prompt: Optional[str] = typer.Argument(None, help="The message to send (or pipe via stdin)."),
    model: List[str] = typer.Option([DEFAULT_MODEL], "--model", "-m", help="Model ID to use (one; `crucible arena` asks several)."),
    thread: Optional[str] = typer.Option(None, "--thread", "-t", help="Thread to continue (a new id starts a thread by that name)."),
    from_checkpoint: Optional[str] = _opt_from(),
    after_debate: Optional[str] = _opt_after_debate(),
    deliberate: bool = typer.Option(
        False, "--deliberate", help="Deliberation: the model critically reviews the conversation so far (the prompt is optional)."
    ),
    join_turn: Optional[str] = _opt_join_turn(),
    attach: Optional[List[str]] = _opt_attach(),
    rag: bool = _opt_rag(),
    web_search: bool = _opt_web(),
    summarizer: Optional[str] = _opt_summarizer(),
    system: Optional[str] = _opt_system(),
    effort: Optional[str] = _opt_effort(),
    angle: Optional[str] = typer.Option(
        None, "--angle", help="The angle the model answers from (e.g. \"security\", \"the case against it\")."
    ),
    format_output: str = _opt_format(),
):
    """
    [bold green]💬 Chat[/bold green] — One model's turn.

    Without --from it continues the model's own latest reply on the thread
    (or the latest answer). With --join-turn it answers an earlier turn's
    question as one more answer of that turn. Supports stdin piping:
    echo "question" | crucible chat -m gpt-6.2-sol
    """
    as_json = _check_format(format_output)
    _load_env()
    if len(model) > 1:
        raise typer.BadParameter("chat asks one model; `crucible arena` asks several", param_hint="--model")
    _check_turn_options(as_json, thread, from_checkpoint, after_debate, join_turn,
                        prompt=prompt, deliberate=deliberate, attach=attach)
    model_id = model[0]

    if prompt is None and not join_turn and not sys.stdin.isatty():
        prompt = sys.stdin.read().strip()
    if not prompt and not deliberate and not join_turn:
        _fail("No prompt provided. Pass a message or pipe via stdin.", as_json)

    _validate_models([model_id], as_json)
    context = _run_context(as_json, summarizer, system, effort)
    documents = _documents(attach, as_json)
    thread_id = thread or (_debate_thread(after_debate, as_json) if after_debate else _gen_thread_id("chat"))
    result = _run(
        _run_turn(prompt or "", [model_id], thread_id, None, _toggles(web_search, rag), as_json, context,
                  parent=from_checkpoint, after_debate=after_debate, documents=documents, deliberate=deliberate,
                  join_turn=join_turn, angles={model_id: angle} if angle else None),
        as_json,
    )
    answer = result["answers"].get(model_id, {})
    out = {"thread_id": thread_id, "model": model_id, "new_thread": result["new_thread"],
           "parent_checkpoint_id": result["parents"].get(model_id), "turn_id": result["turn_id"], **answer}
    if as_json:
        _emit_json(out)
    if answer.get("error"):
        raise typer.Exit(1)


@app.command()
def arena(
    prompt: Optional[str] = typer.Argument(None, help="The question to put to every model (optional with --deliberate)."),
    models: Optional[List[str]] = typer.Option(
        None, "--models", "-m", help="Model IDs to include (repeat the flag)."
    ),
    thread: Optional[str] = typer.Option(
        None, "--thread", "-t", help="Thread to continue (a new id starts a thread by that name)."
    ),
    from_checkpoint: Optional[str] = _opt_from(),
    after_debate: Optional[str] = _opt_after_debate(),
    deliberate: bool = typer.Option(
        False, "--deliberate", help="Deliberation: every model critically reviews the conversation so far; no synthesis."
    ),
    join_turn: Optional[str] = _opt_join_turn(),
    judge: Optional[str] = typer.Option(
        None, "--judge", "-j",
        help="Model that synthesizes the answers (default: one from a provider that didn't answer, when one has a key; else the first model).",
    ),
    no_synthesize: bool = typer.Option(
        False, "--no-synthesize", help="Only collect the individual answers."
    ),
    attach: Optional[List[str]] = _opt_attach(),
    rag: bool = _opt_rag(),
    web_search: bool = _opt_web(),
    summarizer: Optional[str] = _opt_summarizer(),
    system: Optional[str] = _opt_system(),
    effort: Optional[str] = _opt_effort(),
    angle: Optional[List[str]] = typer.Option(
        None, "--angle",
        help="MODEL=ANGLE: the angle that model answers from, e.g. gpt-6.2-astra=security (repeat the flag; "
             "the question stays the same for every model).",
    ),
    author: Optional[str] = typer.Option(
        None, "--author",
        help="The model that wrote what is reviewed (a plan, a draft, code): left out of the default models, "
             "kept out of the synthesis, and named in a note when it or its provider reviews.",
    ),
    format_output: str = _opt_format(),
):
    """
    [bold green]⚔️  Arena Mode[/bold green] — Multi-model parallel answers.

    Every model answers the same prompt independently (each on its own branch),
    then one model synthesizes the answers. Without --from, each model
    continues its own latest reply, so models that answered side by side keep
    their own conversations. With --join-turn the models (-m, required)
    answer an earlier turn's question as more answers of that turn, without
    asking its other models again; no synthesis (`crucible synthesize`
    combines the whole turn). With --angle each model can review from its
    own angle; `crucible synthesize --mode issues` then lists every problem
    they raised. Exits 1 if any model or the synthesis failed.
    """
    as_json = _check_format(format_output)
    _load_env()
    _check_turn_options(as_json, thread, from_checkpoint, after_debate, join_turn,
                        prompt=prompt, deliberate=deliberate, attach=attach)
    if join_turn and not models:
        raise typer.BadParameter("--join-turn needs the model(s) to add (-m)", param_hint="--models")
    if join_turn and judge:
        raise typer.BadParameter("--join-turn writes no synthesis; use `crucible synthesize`", param_hint="--judge")
    if not prompt and not deliberate and not join_turn:
        _fail("No prompt provided. Pass the question as an argument.", as_json)
    resolved = _validate_models(models, as_json, author)
    angles = _parse_angles(angle, resolved)
    avoid = [f] if (f := family_of(author)) else []
    synthesizer = None if (no_synthesize or deliberate or join_turn) else (judge or default_synthesizer(resolved, avoid_families=avoid))
    if synthesizer:
        _validate_models([synthesizer], as_json)
    context = _run_context(as_json, summarizer, system, effort)
    documents = _documents(attach, as_json)
    thread_id = thread or (_debate_thread(after_debate, as_json) if after_debate else _gen_thread_id("arena"))

    result = _run(
        _run_turn(prompt or "", resolved, thread_id, synthesizer, _toggles(web_search, rag), as_json, context,
                  parent=from_checkpoint, after_debate=after_debate, documents=documents, deliberate=deliberate,
                  join_turn=join_turn, angles=angles, requested=models or [], author=author),
        as_json,
    )
    if as_json:
        _emit_json(result)
    failed = any(a["error"] for a in result["answers"].values())
    if failed or (result["synthesis"] and result["synthesis"]["error"]):
        raise typer.Exit(1)


async def _run_turn(prompt, models, thread_id, synthesizer, toggles, as_json, context=None, *,
                    parent=None, after_debate=None, documents=None, deliberate=False, join_turn=None, angles=None,
                    requested=None, author=None):
    """One turn by every model in ``models`` (chat is one model), then the
    synthesis if a synthesizer is set; with ``join_turn``, those models'
    answers to that earlier turn. ``requested`` is what the person asked
    for (``models`` resolved from it), which says whether defaults were
    left out for want of a key."""
    from rich.markup import escape

    from app.services.arena import LateAnswers, open_graph, run_arena
    from app.services.chat import name_new_thread
    from app.services.context import DEFAULT_CONTEXT
    from app.cli_display import (
        ArenaDisplay, ReplyDisplay, print_header, print_info, print_legend, print_metrics, print_success, print_error,
        print_warnings, render_synthesis,
    )
    from app.services.metrics import turn_total

    single = len(models) == 1 and not synthesizer
    late = LateAnswers()
    result: Dict[str, Any] = {
        "thread_id": thread_id, "prompt": prompt, "new_thread": False, "turn_id": None,
        "parent_checkpoint_id": None, "parents": {}, "answers": {}, "synthesis": None, "warnings": [],
    }
    display = None
    if not as_json:
        if not single:
            print_header()
        print_info(f"Thread: [dim]{escape(thread_id)}[/dim]")
        if not single:
            print_info(f"Models: {escape(', '.join(models))}")

    async with open_graph() as graph_app:
        try:
            async for event in run_arena(graph_app, prompt, thread_id, models if requested is None else requested,
                                         toggles, synthesizer,
                                         context=context or DEFAULT_CONTEXT, parent_checkpoint_id=parent,
                                         after_debate=after_debate, documents=documents, is_deliberation=deliberate,
                                         join_turn=join_turn, angles=angles, author=author, late=late):
                kind = event["type"]
                if kind == "start":
                    result.update({k: event[k] for k in ("parent_checkpoint_id", "parents", "new_thread", "turn_id")})
                    result["warnings"] = event.get("warnings") or []
                    if join_turn:
                        result["prompt"] = event["prompt"]
                    if not as_json:
                        print_warnings(result["warnings"])
                        if join_turn:
                            print_info(f"Adding to turn [dim]{event['turn_id']}[/dim]: {escape(event['prompt'])}")
                        if event["new_thread"] and parent is None and after_debate is None:
                            print_info(f"Starting a new thread [dim]{escape(thread_id)}[/dim]")
                        else:
                            for model, cp in event["parents"].items():
                                print_info(f"{escape(model)} continues from [dim]{cp}[/dim]")
                        console.print()
                        display = ReplyDisplay(models[0]) if single else ArenaDisplay(models)
                        display.start()
                elif kind == "token" and display:
                    display.update_token(event["model"], event["token"])
                elif kind == "end":
                    result["answers"][event["model"]] = {
                        k: event.get(k)
                        for k in ("content", "checkpoint_id", "error", "metrics", "angle", "effort", "incomplete",
                                  "attached_documents", "retrieved", "notices")
                    }
                    if display:
                        if event["error"]:
                            display.update_token(event["model"], f"\n[error] {event['error']}")
                        display.finish_model(event["model"])
                elif kind == "synthesis_start" and display:
                    display.stop()
                    display = None
                    print_info(f"Synthesizing with {escape(event['model'])}…")
                elif kind == "synthesis":
                    result["synthesis"] = {k: event.get(k) for k in ("model", "content", "checkpoint_id", "error", "metrics", "incomplete", "legend")}
                    if not as_json:
                        if event["error"]:
                            print_error(f"Synthesis failed: {event['error']}")
                        else:
                            render_synthesis(event["content"], event["model"])
                            print_legend(event.get("legend"))
                            print_metrics(event.get("metrics"))
                            if event.get("incomplete"):
                                print_error(event["incomplete"]["message"])
        finally:
            if display:
                display.stop()
        # A model past the time limit is still answering and billed to the
        # end either way: wait for it and keep its answer (Ctrl-C stops).
        if late.running and not as_json:
            print_info(f"Still waiting for {late.running} model(s) past the time limit: they are billed either way, "
                       "so their answers are kept (Ctrl-C stops waiting).")
        for event in await late.settle():
            result["answers"][event["model"]] = {
                k: event.get(k)
                for k in ("content", "checkpoint_id", "error", "metrics", "angle", "effort", "incomplete",
                          "attached_documents", "retrieved", "notices")
            }
            if not as_json:
                if event["error"]:
                    print_error(f"{event['model']} failed after the time limit: {event['error']}")
                else:
                    render_synthesis(event["content"], event["model"], kind="Late answer")
                    print_metrics(event.get("metrics"))

    answered = [m for m, a in result["answers"].items() if not a["error"] and a["content"]]
    if synthesizer and len(answered) < 2:
        result["synthesis_skipped"] = f"only {len(answered)} model(s) answered; a synthesis needs two"
    if result["new_thread"]:
        await name_new_thread(thread_id, prompt, kind="deliberation" if deliberate else None)
    if not as_json:
        for model, answer in result["answers"].items():
            if answer.get("checkpoint_id"):
                print_info(f"{escape(model)}: checkpoint [dim]{answer['checkpoint_id']}[/dim]")
            if answer.get("angle"):
                print_info(f"  angle: {escape(answer['angle'])}")
            print_metrics(answer.get("metrics"))
            if answer.get("attached_documents"):
                print_info(f"  attached: {escape(', '.join(answer['attached_documents']))}")
            if answer.get("retrieved"):
                print_info(f"  from your documents: {escape(', '.join(answer['retrieved']))}")
            for notice in answer.get("notices") or []:
                print_error(f"{model}: {notice}")
            if answer.get("incomplete"):
                print_error(f"{model}: {answer['incomplete']['message']}")
        if len(result["answers"]) > 1:
            print_metrics(turn_total(a.get("metrics") for a in result["answers"].values()), label="turn")
        if result.get("synthesis_skipped"):
            print_error(f"Synthesis skipped: {result['synthesis_skipped']}.")
        failed = [m for m, a in result["answers"].items() if a["error"]]
        if failed:
            print_error(f"Failed: {', '.join(failed)}. Retry with --from <the checkpoint it continued from> -m <model>.")
        if len(failed) < len(result["answers"]):
            print_success(f"Thread saved: {thread_id}")
    return result


# ─── DEBATE ──────────────────────────────────────────────────────


def debate(
    prompt: str = typer.Argument(..., help="The topic for the debate."),
    models: Optional[List[str]] = typer.Option(
        None, "--models", "-m", help="Model IDs to debate (repeat the flag; at least two different ones)."
    ),
    rounds: Optional[int] = typer.Option(
        None,
        "--rounds",
        "-r",
        min=1,
        max=10,
        help="Maximum number of rounds, 1-10. The default is kept low: later rounds tend to pull models toward each other's answers rather than toward better ones.",
    ),
    judge: Optional[str] = typer.Option(
        None,
        "--judge",
        "-j",
        help="Model that writes the final synthesis, an argument map (default: a model from a provider that isn't debating, when one has a key; else the first participant).",
    ),
    no_synthesize: bool = typer.Option(False, "--no-synthesize", help="Skip the final synthesis."),
    peer_labels: str = typer.Option(
        "anonymous", "--peers", help="How models see each other: anonymous (Participant A, B…) or named (model ids)."
    ),
    sides: Optional[List[str]] = typer.Option(
        None, "--side",
        help="Assign a side to argue (repeat; given to the models in turn, so `--side Yes --side No` splits them). "
        "Each argues its side whatever it thinks, and you judge the strongest case for each.",
    ),
    advocate: Optional[str] = typer.Option(
        None, "--advocate", help="A participant that answers once for itself, then argues against what the others agree on."
    ),
    threshold: Optional[float] = typer.Option(
        None, "--threshold", min=0.0, max=1.0,
        help="Stop early once every model's answer stops changing: similarity to its own previous round (0-1). Measures stability, not agreement.",
    ),
    mode: str = typer.Option("all", "--mode", help="With both --threshold and --convergence-judge: all = both must hold, any = either is enough."),
    convergence_judge: Optional[str] = typer.Option(
        None, "--convergence-judge", help="Model that judges whether the models now agree; stops the debate if they do."
    ),
    thread: Optional[str] = typer.Option(
        None, "--thread", "-t", help="Parent thread for the debate (default: a new one)."
    ),
    from_checkpoint: Optional[str] = typer.Option(
        None, "--from", help="Checkpoint of --thread the debate starts from: the models see that conversation first."
    ),
    attach: Optional[List[str]] = _opt_attach(),
    rag: bool = _opt_rag(),
    web_search: bool = _opt_web(),
    summarizer: Optional[str] = _opt_summarizer(),
    system: Optional[str] = _opt_system(),
    effort: Optional[str] = _opt_effort(),
    format_output: str = _opt_format(),
):
    """
    [bold yellow]🗣️  Debate Mode[/bold yellow] — Multi-round structured debate.

    Runs the same debate engine as the web UI: each model debates on its own
    branch, sees its peers' previous answers every round, and the debate can
    stop early once answers stop changing or a judge finds agreement. The
    session shows up in the web UI. Ctrl-C stops it; to pause, run fewer
    rounds, then `crucible debates continue` (with --inject to add a message).
    """
    as_json = _check_format(format_output)
    _load_env()
    if mode not in ("all", "any"):
        raise typer.BadParameter("must be 'all' or 'any'", param_hint="--mode")
    if peer_labels not in ("anonymous", "named"):
        raise typer.BadParameter("must be 'anonymous' or 'named'", param_hint="--peers")
    if from_checkpoint and not thread:
        raise typer.BadParameter("--from needs --thread (the checkpoint's thread)", param_hint="--from")
    if sides and advocate:
        raise typer.BadParameter("choose --side or --advocate, not both", param_hint="--advocate")
    if (sides or advocate) and convergence_judge:
        raise typer.BadParameter(
            "nobody is meant to agree with assigned sides or a devil's advocate; stop on --threshold or the rounds",
            param_hint="--convergence-judge",
        )
    if advocate and models and advocate not in models:
        raise typer.BadParameter("the devil's advocate must be one of the -m models", param_hint="--advocate")
    if models and len(set(models)) < len(models):
        raise typer.BadParameter("each model can take part once", param_hint="--models")
    resolved = _validate_models(models, as_json)
    if len(resolved) < 2:
        _fail("A debate needs at least two different models with API keys.", as_json)
    # None: the service picks it (a model from a provider that isn't debating).
    synthesizer = judge
    for extra in filter(None, [synthesizer, convergence_judge]):
        _validate_models([extra], as_json)
    context = _run_context(as_json, summarizer, system, effort)
    documents = _documents(attach, as_json)

    if rounds is None:
        from app.services.debate import DEFAULT_ROUNDS

        rounds = DEFAULT_ROUNDS
    policy = {
        "max_rounds": rounds,
        "convergence_threshold": threshold,
        "llm_judge": convergence_judge,
        "mode": mode,
    }
    result = _run(
        _run_debate(
            prompt, resolved, thread or _gen_thread_id("debate"), policy, synthesizer,
            _toggles(web_search, rag), as_json, peer_labels, context,
            parent=from_checkpoint, documents=documents, synthesize=not no_synthesize,
            stance=_stance(resolved, sides, advocate),
        ),
        as_json,
    )
    if as_json:
        _emit_json(result)
    if result["failed"] or (result["synthesis"] and result["synthesis"].get("error")):
        raise typer.Exit(1)


# "deliberate" was this command's first name; Deliberation itself is
# `chat --deliberate` / `arena --deliberate`.
app.command("debate")(debate)
app.command("deliberate", hidden=True)(debate)


def _stance(models, sides, advocate):
    from app.services.stances import stance_from_choices

    return stance_from_choices(models, sides, advocate)


async def _run_debate(prompt, models, thread_id, policy, synthesizer, toggles, as_json, peer_labels="anonymous",
                      context=None, *, parent=None, documents=None, synthesize=True, stance=None):
    from app.services import debate as debate_svc
    from app.services.arena import open_graph
    from app.services.runs import fork_point

    async with open_graph() as graph_app:
        if parent:
            # Before the session exists: a bad checkpoint leaves nothing behind.
            await fork_point(graph_app, thread_id, parent)
        session = debate_svc.create_session(
            parent_thread_id=thread_id,
            participants=models,
            termination_policy=policy,
            auto_synthesize=synthesize,
            synthesizer_model=synthesizer,
            peer_labels=peer_labels,
            stance=stance,
        )
        events = debate_svc.run_debate(graph_app, session["session_id"], prompt, toggles, documents or {},
                                       parent_checkpoint_id=parent, context=context)
        return await _follow_debate(events, session, prompt, as_json, f"up to {policy['max_rounds']} round(s)")


async def _follow_debate(events, session, prompt, as_json, plan: str) -> Dict[str, Any]:
    """Show (or collect) a debate run's events. The run records its own
    status; Ctrl-C (how a CLI debate is stopped) leaves it interrupted."""
    from contextlib import aclosing

    from rich.markup import escape

    from app.services import debate as debate_svc
    from app.cli_display import (
        ArenaDisplay, print_header, print_info, print_metrics, print_success, print_error, render_synthesis,
    )
    from app.registry import display_name
    from app.services.metrics import describe_usage

    session_id, thread_id = session["session_id"], session["parent_thread_id"]
    models = list(dict.fromkeys(session["participants"]))
    labels = debate_svc.peer_legend(session)
    result: Dict[str, Any] = {
        "session_id": session_id,
        "thread_id": thread_id,
        "prompt": prompt,
        "models": models,
        "labels": labels,
        "rounds": [],
        "converged": None,
        "synthesis": None,
        "failed": {},
        "errors": [],
        "warnings": debate_svc.role_warnings(session),
    }
    if not as_json:
        print_header()
        print_info(f"Thread: [dim]{escape(thread_id)}[/dim]  Session: [dim]{session_id}[/dim]")
        for warning in result["warnings"]:
            print_info(f"[yellow]Note:[/yellow] {escape(warning)}")
        print_info(f"Models: {escape(', '.join(models))}  ·  {plan}")
        if labels:
            print_info("They see each other as: " + escape(", ".join(f"{label} = {m}" for m, label in labels.items())))

    display = None
    current: Optional[Dict[str, Any]] = None
    try:
        async with aclosing(events):
            async for event in events:
                kind = event["type"]
                if kind == "debate_round_start":
                    current = {"round": event["round"], "responses": {}, "errors": {}, "convergence_score": None,
                               "verdict": None, "metrics": {}, "judge_usage": None}
                    result["rounds"].append(current)
                    if not as_json:
                        console.print()
                        console.rule(f"Round {event['round'] + 1}" + (" · independent answers" if event["round"] == 0 else ""))
                        display = ArenaDisplay(models)
                        display.start()
                elif kind == "stream_token" and display and current is not None:
                    display.update_token(event["model"], event["token"])
                elif kind == "stream_end" and current is not None:
                    current["responses"][event["model"]] = event.get("content", "")
                    current["metrics"][event["model"]] = event.get("metrics")
                    if display:
                        display.finish_model(event["model"])
                elif kind == "error":
                    if event.get("model") and current is not None:
                        current["errors"][event["model"]] = event["message"]
                        result["failed"].setdefault(event["model"], []).append(current["round"])
                        if display:
                            display.update_token(event["model"], f"\n[error] {event['message']}")
                            display.finish_model(event["model"])
                    else:
                        result["errors"].append(event["message"])
                        if display:
                            display.stop()
                            display = None
                        if not as_json:
                            print_error(event["message"])
                elif kind == "debate_round_end":
                    if display:
                        display.stop()
                        display = None
                    if current is not None:
                        current["convergence_score"] = event.get("convergence_score")
                        current["verdict"] = event.get("verdict")
                        current["judge_usage"] = event.get("judge_usage")
                        if not as_json:
                            for model, metrics in current["metrics"].items():
                                print_metrics(metrics, label=display_name(model))
                            if event.get("judge_usage"):
                                print_info(f"  [dim]agreement judge: {escape(describe_usage(event['judge_usage']))}[/dim]")
                    verdict = event.get("verdict")
                    if not as_json and verdict:
                        what = "judge" if verdict["method"] == "judge" else "stability"
                        score = f" {verdict['score']:.3f}" if verdict.get("score") is not None else ""
                        print_info(f"{what}:{score} · {'stop' if verdict['reached'] else 'go on'}"
                                   + (f" ({escape(str(verdict['reason']))})" if verdict.get("reason") else ""))
                elif kind == "debate_converged":
                    result["converged"] = {k: event.get(k) for k in ("round", "score", "reason", "method")}
                    if not as_json:
                        why = "the models agree" if event.get("method") == "judge" else "answers stopped changing"
                        print_success(f"Stopped after round {event['round'] + 1}: {why} ({event.get('reason')})")
                elif kind == "debate_synthesis_start" and not as_json:
                    print_info(f"Writing the argument map with {escape(event['model'])}…")
                elif kind == "debate_synthesis_end":
                    result["synthesis"] = {k: event.get(k) for k in ("model", "content", "checkpoint_id", "error", "metrics")}
                    if not as_json:
                        if event.get("error"):
                            print_error(event["error"] + f" Retry: crucible synthesize -d {session_id} -j <another model>")
                        if event.get("content"):
                            render_synthesis(event["content"], event["model"], kind="Argument map")
                            print_metrics(event.get("metrics"))
                elif kind == "debate_session_status":
                    result["status"] = event.get("status")
    except (KeyboardInterrupt, asyncio.CancelledError):
        if not as_json:
            console.print()
            print_error(f"Interrupted. Resume with: crucible debates continue {session_id}")
        raise
    finally:
        if display:
            display.stop()

    if not result["rounds"] and result["errors"]:
        raise ValueError(result["errors"][0])
    result["total"] = debate_svc.rounds_total(result["rounds"], (result["synthesis"] or {}).get("metrics"))
    if not as_json:
        console.print()
        print_metrics(result["total"], label="debate")
        if result["failed"]:
            print_error("Failed: " + ", ".join(f"{m} (round {', '.join(str(r + 1) for r in rs)})"
                                                 for m, rs in result["failed"].items()))
        print_success(f"Debate saved: {session_id} (thread {thread_id})")
    return result


@debates_app.command("list")
def debates_list(
    thread: Optional[str] = typer.Option(None, "--thread", "-t", help="Only this thread's debates."),
    format_output: str = _opt_format(),
):
    """Debate sessions, newest first, with their question."""
    as_json = _check_format(format_output)
    _load_env()
    from rich.table import Table
    from rich.text import Text

    from app.core import database as db
    from app.services import debate as debate_svc

    db.init_db()
    sessions = [debate_svc.session_view(s) for s in db.list_debate_sessions(thread)]
    if as_json:
        _emit_json({"sessions": sessions})
        return
    table = Table(box=None)
    for col in ("Session", "Question", "Participants", "Rounds", "Status", "Created"):
        table.add_column(col, overflow="fold")
    for s in sessions:
        rounds = (s.get("current_round") or 0) + 1 if s.get("status") not in ("pending", None) else 0
        table.add_row(s["session_id"], Text((s.get("question") or "")[:50]), Text(", ".join(s["participants"])),
                      str(rounds), s.get("status") or "", (s.get("created_at") or "")[:16].replace("T", " "))
    console.print(table)


@debates_app.command("show")
def debates_show(
    session_id: str = typer.Argument(..., help="Debate session id."),
    format_output: str = _opt_format(),
):
    """Every round of every participant, aligned by round, and the argument map."""
    as_json = _check_format(format_output)
    _load_env()

    async def read():
        from app.services import debate as debate_svc
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            return await debate_svc.debate_transcript(graph_app, session_id)

    record = _run(read(), as_json)
    if as_json:
        _emit_json(record)
        return
    from rich.markdown import Markdown
    from rich.text import Text

    from app.cli_display import print_metrics
    from app.services.metrics import describe_usage

    labels = record["labels"]
    injected = {}
    for entry in record["injected"]:
        injected.setdefault(entry["round"], []).append(entry["message"])
    question = None
    for rnd in record["rounds"]:
        if rnd["question"] != question:
            question = rnd["question"]
            console.print(Text(question, style="bold"))
        title = f"Round {rnd['round'] + 1}" + (" · independent answers" if rnd["round"] == 0 else "")
        if rnd.get("score") is not None:
            title += f" · stability {rnd['score']:.3f}"
        console.rule(title)
        for message in injected.get(rnd["round"], []):
            console.print(Text(f"You added: {message}", style="italic"))
        for model, text in rnd["responses"].items():
            console.print(Text(f"{labels.get(model, model)} · {model}", style="bold"))
            console.print(Markdown(text))
            print_metrics((rnd.get("metrics") or {}).get(model))
        for model in rnd["errors"]:
            console.print(Text(f"{labels.get(model, model)} · {model}: no answer this round", style="red"))
        if rnd.get("judge_usage"):
            console.print(Text(f"  agreement judge: {describe_usage(rnd['judge_usage'])}", style="dim"))
    if record["synthesis"]:
        console.rule(f"Argument map · {record['synthesis']['model']}")
        console.print(Markdown(record["synthesis"]["content"]))
        print_metrics(record["synthesis"].get("metrics"))
    console.print()
    print_metrics(record.get("total"), label="debate")


@debates_app.command("continue")
def debates_continue(
    session_id: str = typer.Argument(..., help="Debate session id."),
    rounds: int = typer.Option(1, "--rounds", "-r", min=1, max=10, help="How many more rounds (a debate runs 10 at most in all)."),
    inject: Optional[List[str]] = typer.Option(
        None, "--inject", "-i", help="Add this to the next round's prompts (repeat for more)."
    ),
    rag: Optional[bool] = typer.Option(None, "--rag/--no-rag", help="Search the thread's uploads (default: as the debate started)."),
    web_search: Optional[bool] = typer.Option(None, "--web-search/--no-web-search", help="Web search (default: as the debate started)."),
    summarizer: Optional[str] = typer.Option(None, "--summarizer", help="Summarizer (default: the debate's)."),
    system: Optional[str] = typer.Option(None, "--system", help="System prompt (default: the debate's)."),
    effort: Optional[str] = _opt_effort("the debate's"),
    force: bool = _opt_force(),
    format_output: str = _opt_format(),
):
    """Run more rounds of a stopped debate (resume after a pause, or inject a message)."""
    as_json = _check_format(format_output)
    _load_env()
    context = _debate_context(as_json, session_id, summarizer, system, effort)

    async def go():
        from app.core import database as db
        from app.services import debate as debate_svc
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            session = db.get_debate_session(session_id)
            if not session:
                raise ValueError(f"Debate session {session_id} not found.")
            events = debate_svc.continue_debate(graph_app, session_id, rounds, inject or (),
                                                _stored_toggles(session, web_search, rag), context=context, force=force)
            return await _follow_debate(events, session, "", as_json, f"{rounds} more round(s)")

    result = _run(go(), as_json)
    if as_json:
        _emit_json(result)
    if result["failed"]:
        raise typer.Exit(1)


def _stored_toggles(session, web_search: Optional[bool], rag: Optional[bool]):
    """The debate's start toggles with the ones given on the command line;
    None when none was given, so the run uses what the debate stored."""
    if web_search is None and rag is None:
        return None
    toggles = dict((session.get("settings") or {}).get("toggles") or {})
    if web_search is not None:
        toggles["use_web_search"] = web_search
    if rag is not None:
        toggles["use_rag"] = rag
    return toggles


@debates_app.command("redirect")
def debates_redirect(
    session_id: str = typer.Argument(..., help="Debate session id."),
    prompt: str = typer.Argument(..., help="The new question the debate continues on."),
    rounds: Optional[int] = typer.Option(None, "--rounds", "-r", min=1, max=10, help="Rounds on the new question (default: the debate's own)."),
    attach: Optional[List[str]] = _opt_attach(),
    rag: Optional[bool] = typer.Option(None, "--rag/--no-rag", help="Search the thread's uploads (default: as the debate started)."),
    web_search: Optional[bool] = typer.Option(None, "--web-search/--no-web-search", help="Web search (default: as the debate started)."),
    summarizer: Optional[str] = typer.Option(None, "--summarizer", help="Summarizer (default: the debate's)."),
    system: Optional[str] = typer.Option(None, "--system", help="System prompt (default: the debate's)."),
    effort: Optional[str] = _opt_effort("the debate's"),
    force: bool = _opt_force(),
    format_output: str = _opt_format(),
):
    """Put a new question to a debate: its rounds follow the earlier ones, each
    model keeping what it said."""
    as_json = _check_format(format_output)
    _load_env()
    context = _debate_context(as_json, session_id, summarizer, system, effort)
    documents = _documents(attach, as_json)

    async def go():
        from app.core import database as db
        from app.services import debate as debate_svc
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            session = db.get_debate_session(session_id)
            if not session:
                raise ValueError(f"Debate session {session_id} not found.")
            if rounds:
                policy = {**session["termination_policy"], "max_rounds": rounds}
                db.update_debate_session(session_id, termination_policy=policy)
                session = {**session, "termination_policy": policy}
            events = debate_svc.run_debate(graph_app, session_id, prompt, _stored_toggles(session, web_search, rag),
                                           documents, context=context, force=force)
            policy = session["termination_policy"]
            return await _follow_debate(events, session, prompt, as_json, f"up to {policy.get('max_rounds')} round(s)")

    result = _run(go(), as_json)
    if as_json:
        _emit_json(result)
    if result["failed"]:
        raise typer.Exit(1)


@debates_app.command("delete")
def debates_delete(
    session_id: str = typer.Argument(..., help="Debate session id."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask first."),
    format_output: str = _opt_format(),
):
    """Delete a debate and its lanes (the thread it started from stays if it has anything else)."""
    as_json = _check_format(format_output)
    _load_env()
    from app.core import database as db
    from app.cli_display import print_success

    db.init_db()
    if not db.get_debate_session(session_id):
        _fail(f"Debate session {session_id} not found.", as_json)
    if not yes and not typer.confirm(f"Delete debate {session_id}? This cannot be undone.", err=True):
        return
    db.delete_debate_session(session_id)
    if as_json:
        _emit_json({"deleted": session_id})
    else:
        print_success(f"Deleted {session_id}")


# ─── SYNTHESIZE Command ─────────────────────────────────────────


@app.command()
def synthesize(
    thread: Optional[str] = typer.Option(None, "--thread", "-t", help="Thread whose answers to synthesize."),
    answers: Optional[List[str]] = typer.Option(
        None, "--answers", "-a", help="Checkpoint of an answer to include (repeat; default: the answers to the latest question)."
    ),
    from_checkpoint: Optional[str] = typer.Option(
        None, "--from", help="Where the synthesis goes (default: beside the answers, under their question)."
    ),
    debate: Optional[str] = typer.Option(None, "--debate", "-d", help="Debate session to map."),
    judge: Optional[str] = typer.Option(
        None, "--judge", "-j",
        help="Model that writes it (default: one from a provider that wrote none of the answers, when one has a key; or the debate's synthesizer).",
    ),
    mode: str = typer.Option(
        "merge",
        "--mode",
        help="merge: one answer; compare: a table of where the answers differ; issues: every problem the answers raise, with who raised it (for reviews); checklist: one answer from the components you --keep (without --keep, lists them); ask: answer your --question about them.",
    ),
    keep: Optional[List[str]] = typer.Option(
        None, "--keep", "-k", help="With --mode checklist: a component to keep, as listed (repeat)."
    ),
    question: Optional[str] = typer.Option(None, "--question", "-q", help="With --mode ask: your question about the answers."),
    summarizer: Optional[str] = _opt_summarizer(),
    system: Optional[str] = _opt_system(),
    effort: Optional[str] = _opt_effort(),
    format_output: str = _opt_format(),
):
    """
    [bold cyan]🔬 Synthesize[/bold cyan] — Combine existing answers into one.

    With --thread: the answers to the thread's latest question (each model's
    reply in that turn), or exactly the --answers given, from any branches;
    the synthesis is added beside them. --mode compare tabulates where they
    differ instead; --mode checklist lists their components, then merges the
    ones you --keep; --mode ask answers your --question about them. With
    --debate: every round of every participant becomes an argument map.
    """
    as_json = _check_format(format_output)
    _load_env()
    if bool(thread) == bool(debate):
        raise typer.BadParameter("pass exactly one of --thread or --debate")
    if debate and (answers or from_checkpoint):
        raise typer.BadParameter("--answers and --from go with --thread")
    if debate and (mode != "merge" or keep or question):
        raise typer.BadParameter("--mode, --keep and --question go with --thread")
    from app.services.synthesis import SYNTHESIS_MODES

    if mode not in SYNTHESIS_MODES:
        raise typer.BadParameter(f"--mode is one of {', '.join(SYNTHESIS_MODES)}")
    if mode == "ask" and not (question or "").strip():
        raise typer.BadParameter("--mode ask needs --question")
    if mode == "checklist" and not keep:
        if judge:
            _validate_models([judge], as_json)
        result = _run(_run_list_components(thread, judge, as_json, answers), as_json)
        if as_json:
            _emit_json(result)
        return
    if judge:
        _validate_models([judge], as_json)
    context = _run_context(as_json, summarizer, system, effort)

    if debate:
        context = _debate_context(as_json, debate, summarizer, system, effort)
        result = _run(_run_synthesize_debate(debate, judge, as_json, context), as_json)
    else:
        result = _run(
            _run_synthesize_thread(thread, judge, as_json, context, answers, from_checkpoint,
                                   mode=mode, keep=keep or (), question=question),
            as_json,
        )
    if as_json:
        _emit_json(result)
    if not result.get("synthesis") or result["synthesis"].get("error"):
        raise typer.Exit(1)


async def _run_list_components(thread_id, model, as_json, answers=None):
    from rich.markup import escape

    from app.services.arena import answer_components, open_graph
    from app.cli_display import print_header, print_info, print_usage

    async with open_graph() as graph_app:
        result = await answer_components(graph_app, thread_id, answers, model)
    if not as_json:
        print_header()
        print_info("Components of the answers. Keep the ones you want with --mode checklist --keep \"<text>\" (repeat):")
        for i, c in enumerate(result["components"], 1):
            console.print(f"  {i}. {escape(c['text'])}  [dim]({escape(', '.join(c['sources']))})[/dim]")
        print_usage(result["usage"])
    return result


async def _run_synthesize_thread(thread_id, judge, as_json, context, answers=None, parent=None, *,
                                 mode="merge", keep=(), question=None):
    from rich.markup import escape

    from app.services.arena import open_graph, synthesize_thread
    from app.cli_display import (
        print_error, print_header, print_info, print_legend, print_metrics, print_success, print_warnings, render_synthesis,
    )

    result: Dict[str, Any] = {"thread_id": thread_id, "parent_checkpoint_id": None, "answers": [], "synthesis": None,
                              "warnings": []}
    if not as_json:
        print_header()
    async with open_graph() as graph_app:
        async for event in synthesize_thread(graph_app, thread_id, judge, context=context,
                                             checkpoint_ids=answers, parent_checkpoint_id=parent,
                                             mode=mode, keep=keep, question=question):
            if event["type"] == "start":
                result["parent_checkpoint_id"] = event["parent_checkpoint_id"]
                result["warnings"] = event.get("warnings") or []
                if not as_json:
                    print_warnings(result["warnings"])
            elif event["type"] == "end":
                result["answers"].append({k: event.get(k) for k in ("model", "content", "checkpoint_id", "metrics", "incomplete")})
            elif event["type"] == "synthesis_start" and not as_json:
                print_info(f"Synthesizing {len(result['answers'])} answers "
                           f"({escape(', '.join(a['model'] for a in result['answers']))}) with {escape(event['model'])}…")
            elif event["type"] == "synthesis":
                result["synthesis"] = {k: event.get(k) for k in ("model", "content", "checkpoint_id", "error", "metrics", "incomplete", "legend")}
                if not as_json:
                    if event["error"]:
                        print_error(f"Synthesis failed: {event['error']}")
                    else:
                        render_synthesis(event["content"], event["model"])
                        print_legend(event.get("legend"))
                        print_metrics(event.get("metrics"))
                        if event.get("incomplete"):
                            print_error(event["incomplete"]["message"])
                        print_success(f"Saved at {event['checkpoint_id']} (under {result['parent_checkpoint_id']})")
    return result


async def _run_synthesize_debate(session_id, judge, as_json, context):
    from app.core import database as db
    from app.services import debate as debate_svc
    from app.services.arena import open_graph
    from app.cli_display import print_header, print_info, print_error, render_synthesis

    result: Dict[str, Any] = {"session_id": session_id, "synthesis": None}
    async with open_graph() as graph_app:
        if not db.get_debate_session(session_id):
            raise ValueError(f"Debate session {session_id} not found.")
        if not as_json:
            print_header()
        async for event in debate_svc.synthesize_session(graph_app, session_id, prompt="", synthesizer=judge,
                                                         context=context):
            if event["type"] == "error":
                raise ValueError(event["message"])
            if event["type"] == "debate_synthesis_start" and not as_json:
                print_info(f"Writing the argument map with {event['model']}…")
            elif event["type"] == "debate_synthesis_end":
                result["synthesis"] = {k: event.get(k) for k in ("model", "content", "checkpoint_id", "error")}
                if not as_json:
                    if event.get("error"):
                        print_error(event["error"])
                    if event.get("content"):
                        render_synthesis(event["content"], event["model"], kind="Argument map")
    return result


# ─── Reading and editing threads ─────────────────────────────────


@app.command()
def tree(
    thread: str = typer.Option(..., "--thread", "-t", help="Thread ID to visualize."),
    open_browser: bool = typer.Option(
        False, "--open", "-o", help="Open the thread in the web UI instead."
    ),
    format_output: str = _opt_format(),
):
    """
    [bold magenta]🌳 Tree View[/bold magenta] — The conversation tree, with each node's checkpoint id.
    """
    as_json = _check_format(format_output)
    _load_env()
    if open_browser:
        import webbrowser
        from urllib.parse import quote

        base = os.getenv("CRUCIBLE_WEB_URL", "http://localhost:3000").rstrip("/")
        webbrowser.open(f"{base}/?thread={quote(thread)}")
        from app.cli_display import print_success

        print_success("Opened in browser.")
        return

    async def read():
        from app.services import history
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            if as_json:
                return await history.compact_tree(graph_app, thread)
            data = await history.thread_tree(graph_app, thread)
            if not data["nodes"]:
                await history.compact_tree(graph_app, thread)  # raises for an unknown thread
            return data

    data = _run(read(), as_json)
    if as_json:
        _emit_json(data)
        return
    from rich.markup import escape

    from app.cli_display import render_ascii_tree, print_header, print_info

    print_header()
    if not data["nodes"]:
        _only_debates(thread)
        return
    print_info(f"Thread: {escape(thread)} ({len(data['nodes'])} nodes)")
    console.print()
    render_ascii_tree(data["nodes"], data["edges"], data["current_checkpoint"])


def _only_debates(thread_id: str) -> None:
    from app.core import database as db
    from app.cli_display import print_info

    sessions = db.list_debate_sessions(thread_id)
    ids = ", ".join(s["session_id"] for s in sessions)
    print_info(f"Thread {thread_id} holds only debates so far ({ids}): crucible debates show <id>")


@app.command()
def messages(
    thread: str = typer.Option(..., "--thread", "-t", help="Thread to read."),
    at: Optional[str] = typer.Option(None, "--at", help="Read the path to this checkpoint (default: the latest answer)."),
    format_output: str = _opt_format(),
):
    """The conversation on one path of a thread, as the chat view shows it."""
    as_json = _check_format(format_output)
    _load_env()

    async def read():
        from app.services import history
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            if at:
                return await history.path_at(graph_app, thread, at)
            data = await history.thread_tree(graph_app, thread)
            if not data["nodes"]:
                await history.compact_tree(graph_app, thread)  # raises for an unknown thread
            return data["messages"]

    msgs = _run(read(), as_json)
    if as_json:
        _emit_json({"thread_id": thread, "checkpoint_id": at, "messages": msgs})
        return
    if not msgs:
        _only_debates(thread)
        return
    from rich.markdown import Markdown
    from rich.markup import escape

    for m in msgs:
        if m.get("kind") == "summary":
            console.rule("[dim]Earlier history summarized: later replies were written from this[/dim]")
            console.print(Markdown(m.get("content") or ""), style="dim")
            continue
        who = "You" if m.get("role") == "user" else (m.get("model_name") or m.get("model") or "Assistant")
        if m.get("kind") == "synthesis":
            who = f"Synthesis · {who}"
        console.rule(f"{escape(who)}  [dim]{m.get('checkpoint_id') or ''}[/dim]")
        console.print(Markdown(m.get("content") or ""))
        recalled = (m.get("context") or {}).get("recalled") or []
        if recalled:
            console.print(f"[dim]Recall brought back {len(recalled)} earlier message(s) for this reply.[/dim]")


@app.command()
def node(
    checkpoint: str = typer.Argument(..., help="The node (a checkpoint id from `crucible tree`)."),
    thread: str = typer.Option(..., "--thread", "-t", help="Thread the node is on."),
    name: Optional[str] = typer.Option(None, "--name", help="Name its branch (an empty string clears the name)."),
    bookmark: Optional[bool] = typer.Option(None, "--bookmark/--no-bookmark", help="Bookmark it, or remove the bookmark."),
    format_output: str = _opt_format(),
):
    """Name a node's branch or bookmark it; `crucible tree` shows both."""
    from app.cli_display import print_error, print_success

    as_json = _check_format(format_output)
    if name is None and bookmark is None:
        print_error("Give --name and/or --bookmark/--no-bookmark.")
        raise typer.Exit(2)
    _load_env()

    async def run():
        from app.services import subtree
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            return await subtree.label_node(graph_app, thread, checkpoint, name=name, bookmarked=bookmark)

    note = _run(run(), as_json)
    if as_json:
        _emit_json(note)
        return
    from rich.markup import escape

    print_success(
        f"{escape(checkpoint)}: name {escape(note['name']) if note['name'] else '(none)'}, "
        f"{'bookmarked' if note['bookmarked'] else 'not bookmarked'}."
    )


@app.command("summarize-branch")
def summarize_branch(
    checkpoint: str = typer.Argument(..., help="The node whose subtree to summarize (a checkpoint id)."),
    thread: str = typer.Option(..., "--thread", "-t", help="Thread the node is on."),
    model: Optional[str] = typer.Option(None, "--model", "-m", help="Model that writes it (default: the summarizer)."),
    clear: bool = typer.Option(False, "--clear", help="Forget the node's subtree summary instead."),
    format_output: str = _opt_format(),
):
    """Summarize a node and everything that branches from it, stored on the
    node (the web UI shows it on a collapsed subtree). Nothing is added to
    the conversation."""
    from app.cli_display import print_error, print_success

    as_json = _check_format(format_output)
    if clear and model:
        print_error("--clear takes no --model.")
        raise typer.Exit(2)
    _load_env()

    async def run():
        from app.services import subtree
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            if clear:
                await subtree.clear_subtree_summary(graph_app, thread, checkpoint)
                return None
            return await subtree.summarize_subtree(graph_app, thread, checkpoint, model=model)

    result = _run(run(), as_json)
    if as_json:
        _emit_json(result or {"thread_id": thread, "node_id": checkpoint, "summary": None})
        return
    if result is None:
        print_success("Summary removed.")
        return
    from rich.markdown import Markdown
    from app.registry import display_name

    from app.cli_display import print_usage

    console.rule(f"[dim]{result['nodes']} messages, by {display_name(result['model'])}[/dim]")
    console.print(Markdown(result["summary"]))
    print_usage(result.get("usage"))


@app.command()
def context(
    thread: str = typer.Option(..., "--thread", "-t", help="Thread to measure."),
    at: Optional[str] = typer.Option(None, "--at", help="Branch point to measure from (default: the latest answer)."),
    models: Optional[List[str]] = typer.Option(
        None, "--models", "-m", help="Models to measure for (repeat the flag; default: the model that answered there)."
    ),
    format_output: str = _opt_format(),
):
    """How much of the conversation the next turn would send each model, and
    whether it answers from a summary (approximate: one tokenizer for all)."""
    as_json = _check_format(format_output)
    _load_env()

    async def read():
        from app.services import history
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            return await history.context_report(graph_app, thread, at, models or [])

    report = _run(read(), as_json)
    if as_json:
        _emit_json(report)
        return
    from rich.table import Table
    from rich.text import Text

    from app.registry import display_name

    table = Table(title=f"Next turn from {report['checkpoint_id'] or 'the start'}")
    for column in ("Model", "Messages", "Sent (~tokens)", "Soft limit", "Window", "Summary"):
        table.add_column(column)
    for row in report["models"]:
        summary = (
            "writes one first" if row["summarizes_next"]
            else "answers from it" if row["from_summary"]
            else "exists, not needed" if row["summarized"]
            else "none"
        )
        table.add_row(
            Text(display_name(row["model"])), str(row["messages"]), f"{row['tokens']:,}",
            f"{row['soft_limit']:,}", f"{row['context_window']:,}" if row["context_window"] else "?", summary,
        )
    console.print(table)


@app.command()
def search(
    query: str = typer.Argument(..., help="Text to find (at least two characters)."),
    thread: str = typer.Option(..., "--thread", "-t", help="Thread to search, every branch."),
    format_output: str = _opt_format(),
):
    """Find messages on any branch of a thread."""
    as_json = _check_format(format_output)
    _load_env()
    if len(query.strip()) < 2:
        raise typer.BadParameter("search for at least two characters", param_hint="QUERY")

    async def go():
        from app.services import history
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            return await history.search_thread(graph_app, thread, query)

    results = _run(go(), as_json)
    if as_json:
        _emit_json({"thread_id": thread, "query": query, "results": results})
        return
    from rich.text import Text

    if not results:
        console.print("[dim]No matches.[/dim]")
    for r in results:
        line = Text(r["checkpoint_id"] or "", style="dim")
        line.append(f"  {r['role']}{' · ' + r['model'] if r['model'] else ''}")
        console.print(line)
        console.print(Text(f"  {r['excerpt']}"))


@app.command()
def vote(
    thread: str = typer.Option(..., "--thread", "-t", help="The thread."),
    turn: Optional[str] = typer.Option(None, "--turn", help="The turn's id or one of its replies' checkpoint (default: the latest turn)."),
    show: bool = typer.Option(False, "--show", help="Show the turn's answers blind, as A/B/C without model names, to vote on."),
    best: Optional[str] = typer.Option(None, "--best", help="The best answer: its letter (as --show printed it) or checkpoint."),
    tie: bool = typer.Option(False, "--tie", help="The answers are equally good."),
    all_bad: bool = typer.Option(False, "--all-bad", help="None of them is good."),
    reason: Optional[str] = typer.Option(None, "--reason", help="Why (optional)."),
    task: str = typer.Option("general", "--task", help="Kind of task: general, coding, writing, research, reasoning, other."),
    delete: bool = typer.Option(False, "--delete", help="Remove the turn's vote."),
    format_output: str = _opt_format(),
):
    """
    [bold cyan]🗳 Vote[/bold cyan] — Judge a turn's answers: the best, a tie, or all bad.

    `--show` prints them blind first (the letters are the web UI's); a vote
    names the letter it saw. One vote per turn: voting again replaces it.
    `crucible votes` adds them up into win rates.
    """
    as_json = _check_format(format_output)
    chosen = [flag for flag, on in (("--show", show), ("--best", best), ("--tie", tie), ("--all-bad", all_bad), ("--delete", delete)) if on]
    if len(chosen) != 1:
        from app.cli_display import print_error

        print_error("Give exactly one of --show, --best, --tie, --all-bad, --delete.")
        raise typer.Exit(2)
    _load_env()

    async def run():
        from app.core import database as db
        from app.services import votes
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            turn_id = turn or await votes.latest_turn(graph_app, thread)
            if show:
                data = await votes.turn_answers(graph_app, thread, turn_id)
                letters = votes.blind_letters(data["turn_id"], data["answers"])
                shown = sorted(data["answers"], key=lambda a: letters[a["checkpoint_id"]])
                return {"thread_id": thread, "turn_id": data["turn_id"],
                        "answers": [{"letter": letters[a["checkpoint_id"]],
                                     "content": await _answer_text(graph_app, thread, a["checkpoint_id"])} for a in shown]}
            if delete:
                resolved = (await votes.turn_answers(graph_app, thread, turn_id))["turn_id"]
                if not db.delete_answer_vote(thread, resolved):
                    raise ValueError(f"No vote on turn {resolved}.")
                return {"thread_id": thread, "turn_id": resolved, "deleted": True}
            outcome = "best" if best else "tie" if tie else "all_bad"
            return await votes.vote_turn(graph_app, thread, turn_id, outcome, best=best, reason=reason,
                                         task_type=task, blind=bool(best and len(best) == 1))

    result = _run(run(), as_json)
    if as_json:
        _emit_json(result)
        return
    from rich.markdown import Markdown
    from rich.text import Text

    from app.cli_display import print_success

    if show:
        for a in result["answers"]:
            console.rule(f"Answer {a['letter']}")
            console.print(Markdown(a["content"]))
        console.print(Text(f"Vote: crucible vote -t {thread} --turn {result['turn_id']} --best <letter> | --tie | --all-bad", style="dim"))
    elif delete:
        print_success("Vote removed.")
    else:
        names = {a["checkpoint_id"]: f"{a['letter']} = {a['model_name']}" for a in result["answers"]}
        verdict = {"best": f"best: {names.get(result['winner_checkpoint_id'], '?').split(' = ')[0]}",
                   "tie": "a tie", "all_bad": "all bad"}[result["outcome"]]
        print_success(f"Voted {verdict} ({result['task_type']}).")
        console.print(Text("Revealed: " + ", ".join(names.values())))


async def _answer_text(graph_app, thread_id: str, checkpoint_id: str) -> str:
    from app.services.arena import answer_at

    return (await answer_at(graph_app, thread_id, checkpoint_id))["content"]


@app.command()
def votes(
    task: Optional[str] = typer.Option(None, "--task", help="Only votes on this kind of task."),
    list_votes: bool = typer.Option(False, "--list", help="List the votes instead of the win rates."),
    thread: Optional[str] = typer.Option(None, "--thread", "-t", help="With --list: one thread's votes."),
    format_output: str = _opt_format(),
):
    """Your win rates per model, from your votes (pairwise: a best answer
    wins over each other answer; "all bad" is counted apart)."""
    as_json = _check_format(format_output)
    if thread and not list_votes:
        from app.cli_display import print_error

        print_error("--thread goes with --list.")
        raise typer.Exit(2)
    from app.services import votes as votes_svc

    async def read():
        return {"votes": votes_svc.votes_of(thread)} if list_votes else votes_svc.vote_stats(task)

    result = _run(read(), as_json)
    if as_json:
        _emit_json(result)
        return
    from rich.table import Table
    from rich.text import Text

    if list_votes:
        table = Table(title="Votes")
        for col in ("When", "Thread", "Task", "Outcome", "Best", "Reason"):
            table.add_column(col)
        for v in result["votes"]:
            best = next((a["model_name"] for a in v["answers"] if a["checkpoint_id"] == v["winner_checkpoint_id"]), "")
            table.add_row(str(v["created_at"]), Text(v["thread_id"]), v["task_type"], v["outcome"].replace("_", " "),
                          Text(best), Text(v["reason"] or ""))
        console.print(table)
        return
    table = Table(title=f"Win rates ({result['votes']} votes{', ' + task if task else ''})")
    for col in ("Model", "Win rate", "Wins", "Losses", "Ties", "All bad"):
        table.add_column(col)
    for r in result["models"]:
        rate = f"{r['win_rate'] * 100:.0f}%" if r["win_rate"] is not None else "—"
        table.add_row(Text(r["model_name"]), rate, str(r["wins"]), str(r["losses"]), str(r["ties"]), str(r["all_bad"]))
    console.print(table)


@app.command()
def review(
    thread: str = typer.Option(..., "--thread", "-t", help="The thread whose answers to review."),
    answers: Optional[List[str]] = typer.Option(
        None, "--answers", "-a", help="Checkpoint of an answer to include (repeat; default: the answers to the latest question)."
    ),
    list_only: bool = typer.Option(False, "--list", help="Show the reviews stored on the thread instead of running one."),
    format_output: str = _opt_format(),
):
    """
    [bold cyan]⚖️ Review[/bold cyan] — How the models score each other's answers.

    Each answer gets a letter; every model that wrote one scores the others
    (never its own) from 1 to 10 with a reason, without model names. Shown as
    evidence beside the answers, never as a verdict. One call per author.
    """
    as_json = _check_format(format_output)
    _load_env()
    if list_only and answers:
        raise typer.BadParameter("--list shows stored reviews; it takes no --answers")
    result = _run(_run_review(thread, answers, list_only, as_json), as_json)
    if as_json:
        _emit_json(result)


async def _run_review(thread_id, answers, list_only, as_json):
    from rich.text import Text

    from app.core import database as db
    from app.services import review as review_svc
    from app.services.arena import open_graph
    from app.cli_display import print_header, print_info, print_usage

    if not db.thread_exists(thread_id):
        raise ValueError(f"Thread {thread_id} not found.")
    if list_only:
        reviews = review_svc.reviews_of(thread_id)
    else:
        async with open_graph() as graph_app:
            reviews = [await review_svc.review_answers(graph_app, thread_id, answers)]
    if as_json:
        return {"thread_id": thread_id, "reviews": reviews} if list_only else reviews[0]
    print_header()
    if not reviews:
        print_info("No reviews on this thread yet.")
    for r in reviews:
        console.print(Text(f"Question: {r['question']}", style="bold"))
        for a in sorted(r["answers"], key=lambda a: -(a["average"] or 0)):
            avg = f"{a['average']:.1f}/10" if a["average"] is not None else "not scored"
            console.print(Text(f"  {a['label']}  {a['model_name']}  {avg}  ({len(a['scores'])} reviews)"))
            for s in a["scores"]:
                console.print(Text(f"      {s['reviewer_name']}: {s['score']} — {s['reason']}", style="dim"))
        for model, error in r.get("errors", {}).items():
            console.print(Text(f"  {model} couldn't review: {error}", style="red"))
        print_usage(r.get("usage"))
        print_info("Scores the models gave each other's answers, anonymously and never their own: evidence, not a verdict.")
    return {"thread_id": thread_id, "reviews": reviews}


VERDICT_LABELS = {"holds": "Holds", "does_not_hold": "Doesn't hold", "cant_tell": "Can't tell"}


@app.command()
def check(
    checkpoint: Optional[str] = typer.Argument(None, help="The issue list's checkpoint (a synthesis written with --mode issues)."),
    thread: str = typer.Option(..., "--thread", "-t", help="The issue list's thread."),
    models: Optional[List[str]] = typer.Option(
        None, "--model", "-m", help="A model that checks (repeat; default: the models that wrote the reviews)."
    ),
    list_only: bool = typer.Option(False, "--list", help="Show the checks stored on the thread instead of running one."),
    format_output: str = _opt_format(),
):
    """
    [bold cyan]✔ Check[/bold cyan] — Does each problem of an issue list hold?

    Every checker reads the question and its attached documents and the
    problems, without who raised them, and says of each: holds, doesn't
    hold, or can't tell from the source, with the passage it rests on. The
    verdicts are shown side by side, never tallied. One call per checker.
    """
    as_json = _check_format(format_output)
    _load_env()
    if list_only == bool(checkpoint):
        raise typer.BadParameter("give an issue list's checkpoint, or --list (not both)")
    if list_only and models:
        raise typer.BadParameter("--list shows stored checks; it takes no --model")
    result = _run(_run_check(thread, checkpoint, models, list_only, as_json), as_json)
    if as_json:
        _emit_json(result)


async def _run_check(thread_id, checkpoint, models, list_only, as_json):
    from rich.text import Text

    from app.core import database as db
    from app.services import checks as checks_svc
    from app.services.arena import open_graph
    from app.cli_display import print_header, print_info, print_usage

    if not db.thread_exists(thread_id):
        raise ValueError(f"Thread {thread_id} not found.")
    if list_only:
        found = checks_svc.checks_of(thread_id)
    else:
        async with open_graph() as graph_app:
            found = [await checks_svc.check_issues(graph_app, thread_id, checkpoint, models)]
    if as_json:
        return {"thread_id": thread_id, "checks": found} if list_only else found[0]
    print_header()
    if not found:
        print_info("No checks on this thread yet.")
    for c in found:
        console.print(Text(f"Issue list {c['checkpoint_id']}: checked by "
                           + ", ".join(x["model_name"] for x in c["checkers"]), style="bold"))
        for row in c["issues"]:
            mark = "  (checkers disagree)" if row["disagree"] else ""
            console.print(Text(f"{row['number']}. {row['problem']}{mark}"))
            if row["raised_by"]:
                console.print(Text(f"   raised by {row['raised_by']}", style="dim"))
            for v in row["verdicts"]:
                own = " (its own model raised it)" if v["own"] else ""
                console.print(Text(f"   {v['checker_name']}: {VERDICT_LABELS[v['verdict']]} — {v['reason']}{own}"))
            if not row["verdicts"]:
                console.print(Text("   no verdicts", style="dim"))
        for model, error in c.get("errors", {}).items():
            console.print(Text(f"  {model} couldn't check: {error}", style="red"))
        print_usage(c.get("usage"))
        if c.get("source_truncated"):
            print_info("The attached documents were too long to show the checkers whole.")
        print_info("Each checker's verdict against the source, side by side: read the problems they disagree on yourself.")
    return {"thread_id": thread_id, "checks": found}


@app.command()
def diff(
    checkpoint_a: str = typer.Argument(..., help="One reply's checkpoint (A)."),
    checkpoint_b: str = typer.Argument(..., help="The other reply's checkpoint (B)."),
    thread: str = typer.Option(..., "--thread", "-t", help="The replies' thread."),
    unchanged: bool = typer.Option(False, "--unchanged", "-u", help="Print the sentences both share too, not only their count."),
    format_output: str = _opt_format(),
):
    """What differs between two answers: sentence by sentence, then word by
    word (code and JSON line by line). Reads only."""
    as_json = _check_format(format_output)
    _load_env()

    async def go():
        from app.services import history
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            return await history.diff_answers(graph_app, thread, checkpoint_a, checkpoint_b)

    result = _run(go(), as_json)
    if as_json:
        _emit_json(result)
        return
    from app.cli_display import render_diff

    render_diff(result, unchanged=unchanged)


# ─── SAVED CASES ─────────────────────────────────────────────────


@cases_app.command("save")
def cases_save(
    turn: str = typer.Argument(
        ..., help="The turn: its id, or one of its replies' checkpoints (both in `crucible tree --format json`). "
        "The history is read from that reply's branch."
    ),
    thread: str = typer.Option(..., "--thread", "-t", help="The turn's thread."),
    title: Optional[str] = typer.Option(None, "--title", help="Default: the question, shortened."),
    format_output: str = _opt_format(),
):
    """Save a turn as a case: its question, the conversation before it, its
    documents and settings, every answer and your vote, copied so the case
    outlives the thread. Replay it on other models with `crucible replay`."""
    as_json = _check_format(format_output)
    _load_env()

    async def go():
        from app.services import cases
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            return await cases.save_case(graph_app, thread, turn, title=title)

    case = _run(go(), as_json)
    if as_json:
        _emit_json(case)
        return
    from app.cli_display import print_info, print_success

    print_success(f"Saved case {case['case_id']}: {case['title']}")
    print_info(f"Replay it: crucible replay {case['case_id']} -m <model>")


@cases_app.command("list")
def cases_list(format_output: str = _opt_format()):
    """Saved cases, newest first."""
    as_json = _check_format(format_output)
    _load_env()
    from rich.table import Table
    from rich.text import Text

    from app.core import database as db
    from app.services import cases

    db.init_db()
    rows = cases.list_cases()
    if as_json:
        _emit_json({"cases": rows})
        return
    if not rows:
        from app.cli_display import print_info

        print_info("No saved cases. Save a turn with `crucible cases save -t <thread> <turn>`.")
        return
    table = Table(box=None)
    for col in ("Case", "Title", "Models", "Vote", "Replays", "Saved"):
        table.add_column(col, overflow="fold")
    for c in rows:
        table.add_row(c["case_id"], Text(c["title"]), Text(", ".join(c["model_names"])), "yes" if c["voted"] else "",
                      str(c["replay_count"]), (c["created_at"] or "")[:16].replace("T", " "))
    console.print(table)


def _baseline_line(result: Dict[str, Any]) -> str:
    base = result.get("baseline")
    if result.get("error"):
        return f"failed: {result['error']}"
    if not base:
        return "nothing to compare with: the case has no answer from this model and no answer voted best"
    against = "its own answer in the case" if base["reason"] == "same_model" else f"{base['model_name']}'s answer, voted best"
    return f"against {against}: {result['diff']['summary_text']}"


def _print_replay(replay: Dict[str, Any], *, full: bool = False, show_diff: bool = False) -> None:
    """One replay: each model's new answer (with ``full``), its metrics and
    how it differs from the case's answer it is compared with."""
    from rich.markdown import Markdown
    from rich.text import Text

    from app.cli_display import print_metrics, render_diff

    when = (replay["created_at"] or "")[:16].replace("T", " ")
    console.print(Text(f"Replay {replay['replay_id']} · {when} UTC · thread {replay['thread_id']}", style="bold"))
    for r in replay["results"]:
        console.print(Text(f"  {r['model_name']}", style="bold"), Text(r["model"], style="dim"))
        if full and r.get("content"):
            console.print(Markdown(r["content"]))
        print_metrics(r.get("metrics"))
        console.print(Text(f"  {_baseline_line(r)}", style="red" if r.get("error") else ""))
        if show_diff and r.get("diff"):
            base = r["baseline"]
            render_diff({"a": {"model": base["model"], "model_name": f"{base['model_name']} (case)", "checkpoint_id": ""},
                         "b": {"model": r["model"], "model_name": f"{r['model_name']} (replay)",
                               "checkpoint_id": r.get("checkpoint_id") or ""},
                         **r["diff"]})
    print_metrics(replay.get("total"), label="replay total")


@cases_app.command("show")
def cases_show(
    case_id: str = typer.Argument(..., help="The case."),
    format_output: str = _opt_format(),
):
    """A case: its question, settings, documents, answers with their metrics,
    your vote, and every replay against it."""
    as_json = _check_format(format_output)
    _load_env()
    from app.core import database as db
    from app.services import cases

    db.init_db()
    try:
        case = cases.get_case(case_id)
    except ValueError as e:
        _fail(str(e), as_json)
    if as_json:
        _emit_json(case)
        return
    from rich.markdown import Markdown
    from rich.text import Text

    from app.cli_display import print_metrics

    console.print(Text(f"{case['title']}  ({case['case_id']})", style="bold"))
    console.print(Text(f"Question: {case['question']}"))
    s = case["settings"]
    used = [label for label, on in (("web search", s["use_web_search"]), ("document search", s["use_rag"]),
                                    ("Deliberation", s["is_deliberation"])) if on]
    if s.get("system_prompt"):
        used.append("a system prompt")
    if s.get("summarizer"):
        from app.registry import display_name

        used.append(f"summarizer {display_name(s['summarizer'])}")
    console.print(Text(f"Settings: {', '.join(used) or 'none'}", style="dim"))
    history = f"{len(case['history'])} earlier message(s)" + (" (summarized)" if case["summarized"] else "")
    console.print(Text(f"Context: {history}; documents: {', '.join(d['name'] for d in case['documents']) or 'none'}",
                       style="dim"))
    vote = case.get("vote")
    if vote:
        outcome = {"best": f"best: {next((a['model_name'] for a in case['answers'] if a['model'] == case['best_model']), '?')}",
                   "tie": "a tie", "all_bad": "all bad"}.get(vote["outcome"], vote["outcome"])
        console.print(Text(f"Your vote: {outcome}" + (f" ({vote['reason']})" if vote.get("reason") else "")))
    for a in case["answers"]:
        console.rule(Text(a["model_name"]))
        console.print(Markdown(a["content"] or ""))
        print_metrics(a.get("metrics"))
    print_metrics(case.get("total"), label="turn")
    for replay in case["replays"]:
        console.rule("Replay")
        _print_replay(replay)


@cases_app.command("delete")
def cases_delete(
    case_id: str = typer.Argument(..., help="The case."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask first."),
    format_output: str = _opt_format(),
):
    """Delete a case and its replay records (the threads replays ran in stay)."""
    as_json = _check_format(format_output)
    _load_env()
    from app.core import database as db
    from app.services import cases

    db.init_db()
    if not db.get_case(case_id):
        _fail(f"Case {case_id} not found.", as_json)
    if not yes and not typer.confirm(f"Delete case {case_id} and its replays? This cannot be undone.", err=True):
        return
    cases.delete_case(case_id)
    if as_json:
        _emit_json({"deleted": case_id})
    else:
        from app.cli_display import print_success

        print_success(f"Deleted {case_id}")


@app.command()
def replay(
    case_id: str = typer.Argument(..., help="The saved case (`crucible cases list`)."),
    models: Optional[List[str]] = typer.Option(
        None, "--model", "-m", help="Model to answer the case (repeat the flag). Default: the case's own models."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask first."),
    show_diff: bool = typer.Option(False, "--diff", help="Print each new answer's full diff, not only its summary."),
    format_output: str = _opt_format(),
):
    """
    [bold cyan]Replay[/bold cyan] — Ask today's models a saved case again.

    The case's question goes to each model in a new thread, with the case's
    history, documents and settings; the source thread is never touched. Each
    new answer is compared with the case's answer from the same model, or the
    one you voted best. Every model costs a call: it asks first unless --yes.
    """
    as_json = _check_format(format_output)
    _load_env()
    from app.core import database as db
    from app.services import cases

    db.init_db()
    try:
        plan = cases.replay_plan(case_id, models)
    except ValueError as e:
        _fail(str(e), as_json)
    names = ", ".join(f"{n} ({m})" for n, m in zip(plan["model_names"], plan["models"]))
    typer.echo(f"Replay \"{plan['title']}\" on: {names}", err=True)
    if not yes and not typer.confirm(f"Each of the {len(plan['models'])} model(s) answers once, at its provider's "
                                     "price. Run it?", err=True):
        typer.echo("Not replayed.", err=True)
        return

    async def go():
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            return await cases.replay_case(graph_app, case_id, plan["models"])

    result = _run(go(), as_json)
    if as_json:
        _emit_json(result)
    else:
        _print_replay(result, full=True, show_diff=show_diff)
        from app.cli_display import print_info

        print_info(f"Read it in full: crucible cases show {case_id} · crucible tree -t {result['thread_id']}")
    if any(r.get("error") for r in result["results"]):
        raise typer.Exit(1)


@app.command("delete-branch")
def delete_branch(
    checkpoint: str = typer.Argument(..., help="Checkpoint of the node to delete, with everything below it."),
    thread: str = typer.Option(..., "--thread", "-t", help="The checkpoint's thread."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask first."),
    format_output: str = _opt_format(),
):
    """Delete a node of the conversation tree and every branch below it."""
    as_json = _check_format(format_output)
    _load_env()
    if not yes and not typer.confirm(f"Delete {checkpoint} and everything below it? This cannot be undone.", err=True):
        return

    async def go():
        from app.services import history
        from app.services.arena import open_graph

        async with open_graph() as graph_app:
            return await history.delete_branch(graph_app, thread, checkpoint)

    deleted = _run(go(), as_json)
    if not deleted:
        _fail(f"Checkpoint {checkpoint} not found on thread {thread}.", as_json)
    if as_json:
        _emit_json({"thread_id": thread, "checkpoint_id": checkpoint, "deleted_count": deleted})
    else:
        from app.cli_display import print_success

        print_success(f"Deleted {deleted} checkpoint(s).")


@app.command()
def upload(
    files: Optional[List[str]] = typer.Argument(None, help="Files to upload (.pdf .txt .md .csv)."),
    thread: str = typer.Option(..., "--thread", "-t", help="Thread whose --rag searches these files."),
    list_files: bool = typer.Option(False, "--list", help="List the files kept for this thread instead."),
    format_output: str = _opt_format(),
):
    """Upload files to a thread for retrieval: turns run with --rag search them.
    Uploading a file again replaces it."""
    as_json = _check_format(format_output)
    _load_env()
    from app.core import database as db
    from app.core.database import ThreadDocumentStore

    db.init_db()
    if list_files:
        names = list(ThreadDocumentStore().load(thread))
        if as_json:
            _emit_json({"thread_id": thread, "files": names})
        else:
            console.print("\n".join(names) or "[dim]No files kept for this thread.[/dim]")
        return
    if not files:
        raise typer.BadParameter("name a file to upload, or --list", param_hint="FILES")
    from app.services import rag
    from app.services.uploads import upload_file

    done = []
    for path in files:
        try:
            done.append(upload_file(thread, path, rag.index_document, ThreadDocumentStore()))
        except ValueError as e:
            _fail(str(e), as_json)
    if as_json:
        _emit_json({"thread_id": thread, "uploaded": done})
        return
    from app.cli_display import print_success

    for d in done:
        print_success(f"{d['filename']}: {d['chunks']} chunk(s) indexed for {thread}")


@app.command()
def threads(
    rename: Optional[str] = typer.Option(None, "--rename", help="Thread ID to rename."),
    title: Optional[str] = typer.Option(
        None, "--title", help="New title (used with --rename)."
    ),
    delete: Optional[str] = typer.Option(None, "--delete", help="Thread ID to delete."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask before deleting."),
    format_output: str = _opt_format(),
):
    """
    [bold]🧪 Threads[/bold] — List, rename, or delete threads.
    """
    as_json = _check_format(format_output)
    _load_env()
    from app.services import threads as threads_svc
    from app.cli_display import render_threads_table, print_success, print_header

    if rename and delete:
        raise typer.BadParameter("pass --rename or --delete, not both")
    if title and not rename:
        raise typer.BadParameter("--title goes with --rename", param_hint="--title")
    if rename:
        if not title:
            raise typer.BadParameter("--rename needs --title")
        try:
            threads_svc.rename_thread(rename, title)
        except ValueError as e:
            _fail(str(e), as_json)
        if as_json:
            _emit_json({"thread_id": rename, "title": title.strip()})
        else:
            print_success(f"Renamed {rename} → {title.strip()}")
        return

    if delete:
        if not yes and not typer.confirm(f"Delete thread {delete}? This cannot be undone.", err=True):
            return
        from app.services.threads import default_thread_deleter

        try:
            threads_svc.delete_thread(delete, default_thread_deleter())
        except ValueError as e:
            _fail(str(e), as_json)
        if as_json:
            _emit_json({"deleted": delete})
        else:
            print_success(f"Deleted {delete}")
        return

    thread_list = threads_svc.list_threads()
    if as_json:
        _emit_json({"threads": thread_list})
        return
    print_header()
    render_threads_table(thread_list)


# ─── MODELS and KEYS ─────────────────────────────────────────────


@app.command()
def models(
    format_output: str = _opt_format(),
    all_models: bool = typer.Option(False, "--all", help="Include legacy models."),
):
    """
    [bold]🧠 Models[/bold] — List model IDs and whether their API key is set.
    """
    as_json = _check_format(format_output)
    _load_env()
    from app.services.arena import list_models

    rows = [m for m in list_models() if all_models or not m["legacy"]]
    if as_json:
        _emit_json({"models": rows})
        return
    from rich.table import Table

    table = Table(box=None)
    table.add_column("ID", no_wrap=True)
    table.add_column("Name")
    table.add_column("Key", justify="center")
    table.add_column("Web search", justify="center")
    table.add_column("Effort", justify="left")
    table.add_column("Tier")
    table.add_column("$ / 1M in · out", justify="right")
    for m in rows:
        name = m["name"] + (" [dim](legacy)[/dim]" if m["legacy"] else "")
        price = m.get("price_per_mtok")
        cost = f"{price['input']:g} · {price['output']:g}" if price else "[dim]–[/dim]"
        efforts = m.get("reasoning_efforts")
        effort = ", ".join(efforts) if efforts else ("[dim]not verified[/dim]" if efforts is None else "[dim]–[/dim]")
        # The provider's own ranking (its models page); ★ the reviewer to suggest from the family.
        tier = (m.get("tier") or "[dim]–[/dim]") + (" ★" if m.get("recommended_reviewer") else "")
        table.add_row(m["id"], name, "✓" if m["key_available"] else "[dim]–[/dim]",
                      "✓" if m.get("native_search") else "[dim]–[/dim]", effort, tier, cost)
    console.print(table)
    console.print("[dim]Tier: how each provider ranks its own models on its models page (top, high, mid, fast); "
                  "★ the reviewer to suggest from each provider.[/dim]")
    for m in rows:
        if m.get("note"):
            console.print(f"{m['name']}: {m['note']}", style="dim", markup=False)


@app.command()
def spend(
    by: str = typer.Option("caller", "--by", help="Group by caller (the project that made the calls), session (the agent session, when the platform says), model or day."),
    since: Optional[str] = typer.Option(None, "--since", help="Only calls from this day on (YYYY-MM-DD, UTC)."),
    reconcile: bool = typer.Option(False, "--reconcile", help="Set what each provider billed (its own usage API, "
                                   "read with the usage credentials in .env) against what was recorded, per day. "
                                   "--since defaults to 7 days ago."),
    format_output: str = _opt_format(),
):
    """
    [bold]💸 Spend[/bold] — What the recorded model calls cost, by project, model or day.

    Replies (with the calls made for each), peer reviews, issue checks and
    debate judges. A call recorded before callers were, or by a process
    that didn't say who it runs for, is "(unknown)".

    With --reconcile, each provider's own bill beside it: xAI for the app's
    API key (XAI_MANAGEMENT_KEY), OpenAI for the project of the app's key
    (OPENAI_ADMIN_KEY), Anthropic for the organization (ANTHROPIC_ORG_KEY,
    an Admin key), Google for the Cloud project (GOOGLE_USAGE_CREDENTIALS).
    """
    as_json = _check_format(format_output)
    from app.services.arena import open_graph
    from app.services.caller import renames_from_env
    from app.services.spend import GROUPINGS, recorded_calls, spend as spend_rows

    if by not in GROUPINGS:
        raise typer.BadParameter(f"--by is one of {', '.join(GROUPINGS)}")
    if reconcile:
        _reconcile(since, as_json)
        return
    try:
        renames = renames_from_env(os.environ)
    except ValueError as e:
        _fail(str(e), as_json)

    async def collect():
        async with open_graph() as graph_app:
            return await recorded_calls(graph_app)

    rows = spend_rows(_run(collect(), as_json), by=by, since=since, renames=renames)
    if as_json:
        _emit_json({"by": by, "since": since, "rows": rows, "cost_usd": sum(r["cost_usd"] for r in rows)})
        return
    from rich.table import Table
    from rich.text import Text

    table = Table(box=None)
    for col, justify in ((by.capitalize(), "left"), ("Calls", "right"), ("In", "right"), ("Out", "right"), ("Cost", "right")):
        table.add_column(col, justify=justify)
    for r in rows:
        cost = f"${r['cost_usd']:,.4f}" + (f" + {r['unpriced']} unpriced" if r["unpriced"] else "")
        if r["plan_calls"]:
            cost += f" + {r['plan_calls']} on a subscription (${r['plan_value_usd']:,.2f} at API prices)"
        label = r["key"] or "(unknown)"
        if by == "session":
            label = f"{r['caller'] or '(unknown)'} · {r['key'] or 'session unknown'}"
        if by == "caller" and r["key"] and r["sources"] != ["platform"]:
            # Named by whoever set the server up, not by the platform: weaker.
            label += f" ({', '.join(s or 'unknown' for s in r['sources'])})"
        table.add_row(Text(label), f"{r['calls']:,}", f"{r['input_tokens']:,}", f"{r['output_tokens']:,}", cost)
    console.print(table)
    console.print(f"[dim]Total ${sum(r['cost_usd'] for r in rows):,.4f}"
                  f"{' since ' + since if since else ''}. Component lists and branch summaries aren't stored, so aren't counted.[/dim]")


def _reconcile(since: Optional[str], as_json: bool) -> None:
    import datetime as dt

    import httpx

    from app.billing import sources_from_env
    from app.registry import FAMILY_META
    from app.services.arena import open_graph
    from app.services.reconcile import compare, gather_bills
    from app.services.spend import recorded_calls

    until = dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=1)
    try:
        start = dt.date.fromisoformat(since) if since else until - dt.timedelta(days=7)
    except ValueError:
        raise typer.BadParameter("--since is a day, YYYY-MM-DD")
    if start >= until:
        raise typer.BadParameter("--since is in the future")

    async def collect():
        async def recorded():
            async with open_graph() as graph_app:
                return await recorded_calls(graph_app)

        async with httpx.AsyncClient(timeout=120) as http:
            return await asyncio.gather(gather_bills(sources_from_env(os.environ, http), start, until), recorded())

    bills, calls = _run(collect(), as_json)
    rows = compare(bills, calls, start, until)
    if as_json:
        _emit_json({"since": start.isoformat(), "until": until.isoformat(), "providers": rows})
        return
    from rich.table import Table
    from rich.text import Text

    def usd(v):
        return "–" if v is None else f"${v:,.2f}"

    def count(v):
        return "–" if v is None else f"{int(v):,}"

    for row in rows:
        label = FAMILY_META.get(row["family"], {}).get("label", row["family"])
        if row["status"] != "ok":
            console.print(Text(f"{label}: {row['status']} — {row['reason']}", style="yellow"))
            recorded_total = row["total"]["recorded_usd"]
            if recorded_total:
                console.print(Text(f"  recorded {usd(recorded_total)} in {row['total']['recorded_calls']} calls", style="dim"))
            console.print()
            continue
        console.print(Text(f"{label} — billed for {row['scope']}", style="bold"))
        table = Table(box=None)
        for col in ("Day", "Billed", "Recorded", "Difference", "Requests billed", "Calls recorded"):
            table.add_column(col, justify="left" if col == "Day" else "right")
        for d in row["days"] + [{"day": "Total", **row["total"]}]:
            if d["day"] != "Total" and not (d["billed_usd"] or d["recorded_usd"] or d["billed_requests"]):
                continue
            table.add_row(d["day"], usd(d["billed_usd"]), usd(d["recorded_usd"]), usd(d["diff_usd"]),
                          count(d["billed_requests"]), count(d["recorded_calls"]))
        console.print(table)
        top = [i for i in row["items"] if i["cost_usd"] >= 0.005][:8]
        if top:
            console.print(Text("  Billed as: " + "; ".join(f"{i['item']} {usd(i['cost_usd'])}" for i in top), style="dim"))
        for note in row["notes"]:
            console.print(Text(f"  {note}", style="dim"))
        console.print()
    console.print(Text(f"UTC days {start} to {until - dt.timedelta(days=1)}. Recorded: every stored reply and call "
                       "(stopped, failed or lost calls have no usage). Billed: each provider's own report, "
                       "which lags by up to a day.", style="dim"))


@app.command("import-data")
def import_data_cmd(
    folder: str = typer.Argument(..., help="The old data folder: a checkout's backend/ (or another installation's state folder)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask before copying."),
    format_output: str = _opt_format(),
):
    """
    [bold]📦 Import data[/bold] — Copy conversations, uploads and the search index from an old folder.

    For a fresh installation (e.g. The Crucible installed as a brunna
    service, which starts with its own empty data): copies the database,
    the uploaded files and the search index from FOLDER into this
    installation's data folder. Refused if this installation already has
    data; never copies a .env. Stop the old copy's web UI first, so its
    search index isn't being written while it is copied.
    """
    as_json = _check_format(format_output)
    from rich.markup import escape as escape_text

    from app.services.data_import import import_data, source_of

    dest = current_storage()
    source = source_of(folder)
    if not yes and not as_json:
        console.print(f"Copy [bold]{escape_text(os.path.dirname(source.db_path))}[/bold] → "
                      f"[bold]{escape_text(os.path.dirname(dest.db_path))}[/bold]?")
        if not typer.confirm("Import", default=False):
            raise typer.Exit(1)
    try:
        copied = import_data(source, dest)
    except ValueError as e:
        _fail(str(e), as_json)
        return
    if as_json:
        _emit_json({"from": os.path.dirname(source.db_path), "to": os.path.dirname(dest.db_path), **copied})
        return
    from app.cli_display import print_success

    db_counts = copied["database"]
    print_success(f"Imported {db_counts['threads']} conversations, {db_counts['debates']} debates, "
                  f"{copied['uploads']} uploaded files{' and the search index' if copied['index'] else ''}.")


@app.command()
def keys(
    set_key: Optional[str] = typer.Option(
        None, "--set", help="Key to set, e.g. OPENAI_API_KEY; the value is asked for without echoing."
    ),
    unset: Optional[str] = typer.Option(None, "--unset", help="Key to remove from backend/.env."),
    format_output: str = _opt_format(),
):
    """Which provider API keys are set (masked), and set or remove one in backend/.env."""
    as_json = _check_format(format_output)
    _load_env()
    from app.services import keys as keys_svc

    try:
        if set_key:
            keys_svc.check_names([set_key])
            keys_svc.key_file()
            value = typer.prompt(set_key, hide_input=True, err=True)
            keys_svc.save_keys({set_key: value})
        elif unset:
            keys_svc.save_keys({unset: ""})
    except ValueError as e:
        _fail(str(e), as_json)
    status = keys_svc.key_status()
    if as_json:
        _emit_json({"keys": status})
        return
    for name, s in status.items():
        console.print(f"{name:20} {s['masked'] if s['set'] else '[dim]not set[/dim]'}")


# ─── CHATGPT Commands ───────────────────────────────────────────


def _plan_account():
    from app.llm.chatgpt_plan import PlanAccount

    return PlanAccount(current_storage().plan_path)


@chatgpt_app.command("login")
def chatgpt_login(
    another_account: bool = typer.Option(False, "--another-account", help="Sign in with another ChatGPT account than before."),
    format_output: str = _opt_format(),
):
    """Sign in with ChatGPT in the browser. Answers use the plan once `crucible chatgpt on` says so."""
    as_json = _check_format(format_output)
    import threading
    import webbrowser

    import httpx

    from app.llm.chatgpt_login import SignIn, SignInFailed

    attempt = SignIn(_plan_account(), another_account)
    typer.echo(f"Opening the browser to sign in with ChatGPT. If it doesn't open, go to:\n{attempt.url}\n\n"
               "If your browser is on another machine, its last page won't load: paste that page's address here.", err=True)

    def pasted() -> None:
        for line in sys.stdin:
            if attempt.answer(line):
                return
            typer.echo("That isn't the address this sign-in ends on.", err=True)

    threading.Thread(target=pasted, daemon=True).start()
    webbrowser.open(attempt.url)
    try:
        attempt.finish()
    except (SignInFailed, httpx.HTTPError) as e:
        _fail(str(e) or type(e).__name__, as_json)
    _chatgpt_status(as_json)


@chatgpt_app.command("on")
def chatgpt_on(format_output: str = _opt_format()):
    """Let OpenAI answers use the plan. One it can't write is asked at the API key, and says so."""
    _chatgpt_turn(True, _check_format(format_output))


@chatgpt_app.command("off")
def chatgpt_off(format_output: str = _opt_format()):
    """Bill OpenAI answers to the API key again, staying signed in."""
    _chatgpt_turn(False, _check_format(format_output))


def _chatgpt_turn(on: bool, as_json: bool) -> None:
    from app.llm.plans import PlanUnavailable

    try:
        _plan_account().turn(on)
    except PlanUnavailable as e:
        _fail(f"{e} (crucible chatgpt login)", as_json)
    _chatgpt_status(as_json)


@chatgpt_app.command("logout")
def chatgpt_logout(format_output: str = _opt_format()):
    """End the ChatGPT sign-in: OpenAI answers go back to the API key."""
    as_json = _check_format(format_output)
    confirmed = _plan_account().sign_out()
    if not confirmed:
        typer.echo("OpenAI didn't confirm that the session ended: disconnect The Crucible in ChatGPT's settings.", err=True)
    _chatgpt_status(as_json)


@chatgpt_app.command("status")
def chatgpt_status(format_output: str = _opt_format()):
    """Whether a ChatGPT plan is in use, and for which models. Exits 1 when the sign-in has ended."""
    _chatgpt_status(_check_format(format_output))


def _chatgpt_status(as_json: bool) -> None:
    from rich.markup import escape

    from app.llm.chatgpt_plan import USAGE_PAGE
    from app.registry import MODEL_REGISTRY

    status = _plan_account().status()
    if status["models"] is not None:
        # Offered here but not on the plan: these stay on the API key.
        status["not_on_plan"] = [m["id"] for m in MODEL_REGISTRY.values()
                                 if m["family"] == "openai" and m["id"] not in status["models"]]
    if as_json:
        _emit_json(status)
    elif status["state"] == "signed out":
        console.print("Not signed in to ChatGPT: OpenAI answers are billed to the API key.")
    elif status["state"] == "ended":
        console.print("[red]The ChatGPT sign-in has ended[/red]: OpenAI answers are billed to the API key. "
                      "Sign in again with: crucible chatgpt login")
    else:
        if status["state"] == "off":
            console.print("Signed in to ChatGPT, but OpenAI answers are still billed to the API key. "
                          "Use the plan with: crucible chatgpt on")
        elif status["state"] == "paused":
            console.print("[yellow]The plan's usage limit was reached[/yellow]: OpenAI answers are billed to the API key for now.")
        else:
            console.print("[green]You're using your ChatGPT plan[/green]: OpenAI answers count toward its usage.")
        models = status["models"]
        console.print("Models: " + (escape(", ".join(models)) if models else "unknown" if models is None else "none"))
        if status.get("not_on_plan"):
            console.print("Not on the plan, so billed to the API key: " + escape(", ".join(status["not_on_plan"])))
        console.print(f"Manage usage: {USAGE_PAGE}")
    if status["state"] == "ended":
        raise typer.Exit(1)


# ─── ANTIGRAVITY and GROK Commands ──────────────────────────────
# Plans whose answers the provider's own program writes (llm/program_plan.py).


def _google_plan():
    from app.llm.google_plan import GooglePlan

    storage = current_storage()
    return GooglePlan(storage.google_plan_path, storage.google_plan_home)


def _grok_plan():
    from app.llm.grok_plan import GrokPlan

    storage = current_storage()
    return GrokPlan(storage.grok_plan_path, storage.grok_plan_home)


def _program_login(plan, before: str) -> None:
    from app.llm.plans import PlanUnavailable

    typer.echo(f"Signing in through {plan.VENDOR}'s own CLI, in a home folder of The Crucible's own.\n{before}\n", err=True)
    try:
        plan.sign_in()
    except PlanUnavailable as e:
        _fail(str(e), False)
    _program_status(plan, False)


def _program_turn(plan, on: bool, as_json: bool) -> None:
    from app.llm.plans import PlanUnavailable

    try:
        plan.turn(on)
    except PlanUnavailable as e:
        _fail(f"{e} ({plan.COMMAND})", as_json)
    _program_status(plan, as_json)


def _program_logout(plan, as_json: bool) -> None:
    from app.llm.plans import PlanUnavailable

    try:
        plan.sign_out()
    except PlanUnavailable as e:
        _fail(str(e), as_json)
    _program_status(plan, as_json)


def _program_status(plan, as_json: bool) -> None:
    from datetime import datetime

    from rich.markup import escape

    status = plan.status()
    state, answers, billed = status["state"], plan.ANSWERS, "are billed to the API key"
    if as_json:
        _emit_json(status)
    else:
        console.print({
            "signed out": f"Not signed in to the {plan.CALLED}: {answers} answers {billed}.",
            "ended": f"[red]The {plan.VENDOR} sign-in has ended[/red]: {answers} answers {billed}. "
                     f"Sign in again with: {plan.COMMAND}",
            "suspended": f"[red]{plan.VENDOR} has suspended this account's use of the {plan.CALLED}[/red]: {answers} "
                         f"answers {billed}. Appeal with {plan.VENDOR}, then sign in again with: {plan.COMMAND}",
            "off": f"Signed in to the {plan.CALLED}, but {answers} answers are still billed to the API key. "
                   f"Use the plan with: {plan.COMMAND.removesuffix('login')}on",
            "paused": f"[yellow]The plan's usage limit was reached, or it gave no answer in time[/yellow]: {answers} "
                      f"answers {billed} for now.",
            "in use": f"[green]You're using your {plan.name}[/green] for questions that stand on their own, at a chosen "
                      "reasoning effort. Conversations that go on, web search and helper calls stay on the API key.",
        }[state])
        if state not in ("signed out", "ended", "suspended"):
            models = [m for m in status["models"] or [] if m.startswith(answers.lower())]
            console.print("Models: " + (escape(", ".join(models)) or "unknown"))
            if "efforts" in status:
                console.print("Reasoning efforts: " + ", ".join(status["efforts"]) + " (others stay on the API key)")
            for window in status["remaining"]:
                resets = f", resets {datetime.fromtimestamp(window['resets']):%a %H:%M}" if window["resets"] else ""
                name = "this week" if window["window"] == "weekly" else f"in the {window['window']} window"
                console.print(f"Left {name}: {window['left']:.0%}{resets}")
            console.print(f"About its usage limits: {plan.USAGE_PAGE}")
    if state in ("ended", "suspended"):
        raise typer.Exit(1)


@antigravity_app.command("login")
def antigravity_login():
    """Sign in to Google's Antigravity CLI for The Crucible. Answers use the plan once `crucible antigravity on` says so."""
    _program_login(_google_plan(), "Google may use what is sent on a personal plan to improve its products: turn that off in "
                                   "Antigravity's settings before turning this on.")


@antigravity_app.command("on")
def antigravity_on(format_output: str = _opt_format()):
    """Let Gemini answers use the plan. One it can't write is asked at the API key, and says so."""
    _program_turn(_google_plan(), True, _check_format(format_output))


@antigravity_app.command("off")
def antigravity_off(format_output: str = _opt_format()):
    """Bill Gemini answers to the API key again, staying signed in."""
    _program_turn(_google_plan(), False, _check_format(format_output))


@antigravity_app.command("logout")
def antigravity_logout(format_output: str = _opt_format()):
    """Sign out: Gemini answers go back to the API key."""
    _program_logout(_google_plan(), _check_format(format_output))


@antigravity_app.command("status")
def antigravity_status(format_output: str = _opt_format()):
    """Whether a Google AI plan is in use, and for which models. Exits 1 when the sign-in has ended or Google suspended it."""
    _program_status(_google_plan(), _check_format(format_output))


@grok_app.command("login")
def grok_login():
    """Sign in to xAI's Grok Build CLI for The Crucible. Answers use the subscription once `crucible grok on` says so."""
    _program_login(_grok_plan(), "Before turning this on: opt out of training under your account's data settings, and turn "
                                 "Auto Top-up off (grok.com/dashboard/billing), or use beyond the plan's allowance costs money.")


@grok_app.command("on")
def grok_on(
    effort: Optional[list[str]] = typer.Option(
        None, "--effort", help="A reasoning effort the plan is asked for; repeat for more. Medium unless you say otherwise: "
                               "xAI's Plus plan writes at medium whatever is asked, without saying so."),
    format_output: str = _opt_format(),
):
    """Let Grok answers use the subscription. One it can't write is asked at the API key, and says so."""
    as_json = _check_format(format_output)
    plan = _grok_plan()
    if effort:
        try:
            plan.ask_at(effort)
        except ValueError as e:
            _fail(str(e), as_json)
    _program_turn(plan, True, as_json)


@grok_app.command("off")
def grok_off(format_output: str = _opt_format()):
    """Bill Grok answers to the API key again, staying signed in."""
    _program_turn(_grok_plan(), False, _check_format(format_output))


@grok_app.command("logout")
def grok_logout(format_output: str = _opt_format()):
    """Sign out: Grok answers go back to the API key."""
    _program_logout(_grok_plan(), _check_format(format_output))


@grok_app.command("status")
def grok_status(format_output: str = _opt_format()):
    """Whether an X subscription is in use, and for which models. Exits 1 when the sign-in has ended or xAI suspended it."""
    _program_status(_grok_plan(), _check_format(format_output))


# ─── CATALOG-SYNC Command ───────────────────────────────────────


@app.command("catalog-sync")
def catalog_sync(
    probe: str = typer.Option("new", "--probe", help="Which models get a real test call: new (new/changed/untested), failed (last verdict was a failure), all, none, or effort (only the reasoning-effort levels of offered models that have none recorded)."),
    no_search: bool = typer.Option(False, "--no-search", help="Skip the web-search probe."),
    workers: int = typer.Option(6, "--workers", min=1, help="Parallel probes; lower it if a provider rate-limits."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change without writing catalog.json."),
    format_output: str = typer.Option("rich", "--format", "-f", help=FORMAT_HELP),
):
    """
    [bold]📚 Catalog sync[/bold] — Refresh the model catalog from the providers' own APIs.

    Lists models from OpenAI, Anthropic, Google and xAI, applies overrides.json,
    probes models with a real one-token call (and a web search), and writes
    app/catalog/data/catalog.json. Probes cost a few cents; --probe none is free.
    Reasoning-effort levels come from the listing (Anthropic, xAI) or one
    minimal call per level (OpenAI, Google), for the models the app offers.
    """
    as_json = _check_format(format_output)
    if probe not in ("new", "failed", "all", "none", "effort"):
        raise typer.BadParameter("must be new, failed, all, none or effort", param_hint="--probe")
    _load_env()
    from datetime import date

    from app.catalog import load_catalog, load_overrides, save_catalog, sync_catalog
    from app.catalog.sources import SOURCES
    from app.registry import MODEL_REGISTRY

    today = date.today().isoformat()
    keys = {name: os.getenv(src.env_key) for name, src in SOURCES.items()}
    offered = {str(cfg["id"]) for cfg in MODEL_REGISTRY.values() if cfg.get("desc") != "Legacy"}
    catalog, diff = sync_catalog(
        load_catalog(), keys, overrides=load_overrides(), today=today,
        probe=probe, probe_web_search=not no_search, workers=workers, effort_ids=offered,
    )
    if not dry_run:
        save_catalog(catalog, synced=today)
    report = {
        "written": not dry_run,
        "models": len(catalog),
        "added": diff.added,
        "unlisted": diff.unlisted,
        "changed": diff.changed,
        "probed": diff.probed,
        "skipped_providers": diff.skipped_providers,
    }
    if as_json:
        _emit_json(report)
        return
    from app.cli_display import print_info, print_success

    print_info(f"{len(catalog)} models; added {len(diff.added)}, unlisted {len(diff.unlisted)}, changed {len(diff.changed)}")
    for mid, r in diff.probed.items():
        mark = {True: "✓", False: "✗", None: "·"}[r["chat"]]
        search = {True: "search ✓", False: "search ✗", None: ""}[r["web_search"]]
        efforts = r.get("efforts")
        effort = f"effort: {', '.join(efforts) or 'none'}" if efforts is not None else ""
        console.print(f"  {mark} {mid} {search} {effort} {r['error'] or ''}")
    if diff.skipped_providers:
        print_info(f"No key, left unchanged: {', '.join(diff.skipped_providers)}")
    if not dry_run:
        print_success("Wrote app/catalog/data/catalog.json")
    if diff.added or diff.changed:
        from app.services import scaffold_audit

        history = scaffold_audit.load_history()
        last = max((r["date"] for r in history), default="never")
        print_info(f"Models were added or changed; context scaffolding was last audited: {last}. "
                   "Check it still earns its place: `uv run crucible scaffold-audit --estimate`")


# ─── COMPACTION-EVAL Command ────────────────────────────────────


@app.command("compaction-eval")
def compaction_eval(
    models: Optional[List[str]] = typer.Option(
        None, "--models", "-m",
        help="Models that answer the probes (default: the cheapest offered model of each provider, by the price list). 'oracle' answers iff the value is still in context.",
    ),
    thresholds: Optional[List[int]] = typer.Option(
        None, "--threshold", "-t", help="Compaction thresholds in tokens (repeat). Default: 6000 (dense), 2000 and 4000 (basic)."
    ),
    summarizers: Optional[List[str]] = typer.Option(
        None, "--summarizer", "-s", help="Summarizer models to compare (repeat); one condition per threshold and summarizer. Default: the app's. Gemini takes a thinking level: gemini-3.5-flash@minimal."
    ),
    lengths: Optional[List[int]] = typer.Option(
        None, "--length", "-l", help="Summary length targets in tokens (repeat); one condition per threshold, summarizer and length. Default: no limit (the app's brief)."
    ),
    keeps: Optional[List[str]] = typer.Option(
        None, "--keep", help="What stays verbatim after pruning (repeat): 'recent' (the last 5 messages, the app's rule), 'user' (also every user message within --user-budget, as Codex CLI does) or 'constraints' (also the user's messages that state a rule, within 2,000 tokens). Default: recent."
    ),
    user_budget: int = typer.Option(20_000, "--user-budget", help="Token budget for --keep user (Codex CLI uses 20,000)."),
    instructions: Optional[List[str]] = typer.Option(
        None, "--instruction", help="Summary instruction (repeat): 'brief' (the app's), 'handoff' (Codex CLI's), 'state' (state + index), 'index' (topics only) or 'allsubjects' (brief + keep every subject's specifics, priorities may change). Default: brief."
    ),
    recalls: Optional[List[str]] = typer.Option(
        None, "--recall", help="Bring hidden messages back per request (repeat): 'none', 'keyword', 'embedding' (the app's local embedding model) or 'guided' (a model reads the summary and names what to search for, then keyword search). Default: none."
    ),
    rewriters: Optional[List[str]] = typer.Option(None, "--rewriter", help="Model that chooses search terms for --recall guided (repeat: one condition per model). Default: gpt-6-luna."),
    excerpts: Optional[List[str]] = typer.Option(None, "--excerpt", help="How recalled messages are shown (repeat to compare): 'message' (whole messages, the default) or 'sentences' (only the matching sentences)."),
    later_subject: str = typer.Option("unknown", "--later-subject", help="Task scenario only: what goal reminders say about the subject the conversation later switches to: 'unknown' (nothing), 'announced' (it is next) or 'mentioned' (named as often, as out of scope). Pair runs across values."),
    reasons: bool = typer.Option(
        False, "--reasons",
        help="State every fact with a reason (dense only) and probe the reason oracle too: value and reason must both stay attached to the subject.",
    ),
    asides: bool = typer.Option(False, "--asides", help="State every fact as a throwaway remark (dense only); pair with a run without it."),
    questions: str = typer.Option("direct", "--questions", help="Probe by the subject's name ('direct') or by what it does ('indirect'; dense and task)."),
    fact_variants: str = typer.Option("plain,distractor,update", "--fact-variants", help="Variants the facts cycle through (dense only), e.g. 'plain' for plain facts only."),
    repeat_facts: bool = typer.Option(False, "--repeat-facts", help="Restate every fact once more later with the same value (dense only); pair with a run without it."),
    assistant_facts: float = typer.Option(0.0, "--assistant-facts", help="Share of planted facts stated by the assistant instead of the user (dense and task)."),
    scenario: str = typer.Option("dense", "--scenario", help="dense: specifics everywhere, distractors and updates. task: a stated goal, facts on and off it, then a switch of goal. basic: pilot 1's generic filler."),
    facts: int = typer.Option(24, "--facts", help="Planted facts per scenario (dense only)."),
    seeds: int = typer.Option(3, "--seeds", help="Number of scenarios (different filler and ordering)."),
    exchanges: Optional[int] = typer.Option(None, "--exchanges", help="User/assistant pairs per scenario. Default: 140 (dense), 40 (basic)."),
    compaction: str = typer.Option("live", "--compaction", help="live: summarize turn by turn as the conversation grows. once: one summary when probing starts."),
    baseline: bool = typer.Option(True, "--baseline/--no-baseline", help="Include the never-compact condition (the costliest: every probe reads the full history)."),
    oracle: bool = typer.Option(True, "--oracle/--no-oracle", help="Also probe the availability oracles: 'oracle' (value anywhere in context) and 'oracle-strict' (value next to its subject). No API cost beyond shared live summaries."),
    min_effect: float = typer.Option(0.1, "--min-effect", help="Smallest recall difference that matters (0.1 = 10 points)."),
    concurrency: int = typer.Option(4, "--concurrency", help="Branches run in parallel."),
    db: str = typer.Option("experiments/compaction.sqlite", "--db", help="Separate database for experiment threads."),
    out: Optional[str] = typer.Option(None, "--out", help="Write every probe result as JSON here."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only the oracle answers, with a lossy stand-in summarizer; no API calls."),
    budget: Optional[float] = typer.Option(None, "--budget", help="Hard spending cap in USD for a real run (required). The run is refused if the estimate exceeds it, and stops starting new calls once reached."),
    estimate_only: bool = typer.Option(False, "--estimate", help="Only estimate the cost (a few cents of calibration calls) and exit."),
    rescore: Optional[str] = typer.Option(None, "--rescore", help="Rescore a results file for sibling-value answers (left by chained probes): recall and comparisons within bounds. No API calls; the file is not changed."),
    format_output: str = typer.Option("rich", "--format", "-f", help=FORMAT_HELP),
):
    """
    [bold]🧪 Compaction eval[/bold] — How much planted detail survives summarization?

    Every condition (never compact, and each threshold × summarizer) answers
    the same probes on the same conversation. Real runs call the chosen
    models; results include raw token usage.
    """
    from app.services.compaction_eval import ORACLE, ORACLE_MODES, ORACLES, REASON_ORACLE

    as_json = _check_format(format_output)
    if rescore:
        _rescore_eval(rescore, min_effect, as_json)
        return
    _load_env()
    if reasons and scenario != "dense":
        _fail("--reasons applies to the dense scenario only", as_json)
    if scenario not in ("dense", "task", "basic") or compaction not in ("live", "once"):
        _fail("--scenario is dense|task|basic and --compaction is live|once", as_json)
    if (not set(keeps or []) <= {"recent", "user", "constraints"} or not set(instructions or []) <= {"brief", "handoff", "state", "index", "allsubjects"}
            or not set(recalls or []) <= {"none", "keyword", "embedding", "guided"} or questions not in ("direct", "indirect")
            or later_subject not in ("unknown", "announced", "mentioned")
            or not set(excerpts or []) <= {"message", "sentences"}):
        _fail("--keep is recent|user|constraints, --instruction brief|handoff|state|index|allsubjects, --recall none|keyword|embedding|guided, --questions direct|indirect, --later-subject unknown|announced|mentioned, --excerpt message|sentences", as_json)
    if dry_run and "guided" in (recalls or []):
        # The stand-in would answer the rewriter too: guided recall's terms
        # would be a first sentence, and its numbers would mean nothing.
        _fail("--recall guided needs a model choosing the terms; leave it out of a dry run", as_json)
    if not dry_run and budget is None and not estimate_only:
        _fail("a real run needs --budget (USD); use --estimate to see what it would cost", as_json)
    model_ids = [ORACLE] if dry_run else list(models or _cheapest_models())
    if oracle:
        model_ids += [o for o in ORACLES if o not in model_ids]
        if reasons:
            model_ids.append(REASON_ORACLE)
    if not dry_run:
        from app.services.compaction_eval import split_thinking

        try:
            bases = [split_thinking(s)[0] for s in summarizers or []]
        except ValueError as e:
            _fail(str(e), as_json)
        _validate_models([m for m in model_ids if m not in ORACLE_MODES] + bases + list(rewriters or []), as_json)
    options = {
        "scenario": scenario,
        "facts": facts,
        "seeds": seeds,
        "exchanges": exchanges or (40 if scenario == "basic" else 140),
        "thresholds": thresholds or ([2000, 4000] if scenario == "basic" else [6000]),
        "summarizers": list(summarizers or []),
        "lengths": list(lengths or []),
        "keeps": list(keeps or []),
        "user_budget": user_budget,
        "instructions": list(instructions or []),
        "recalls": list(recalls or []),
        "questions": questions,
        "rewriters": list(rewriters or ["gpt-6-luna"]),
        "asides": asides,
        "reasons": reasons,
        "later_subject": later_subject,
        "excerpts": list(excerpts or ["message"]),
        "assistant_facts": assistant_facts,
        "fact_variants": fact_variants.split(","),
        "repeat_facts": repeat_facts,
        "compaction": compaction,
        "baseline": baseline,
        "concurrency": concurrency,
    }
    result = _run(_run_compaction_eval(model_ids, options, min_effect, db, out, dry_run, budget, estimate_only), as_json)
    if as_json or estimate_only:
        if estimate_only and not as_json:
            return
        _emit_json(result)
        return
    from rich.table import Table

    table = Table(title="Recall by condition", box=None)
    for col in ("condition / model", "recall", "n", "stale", "by variant", "by summaries survived"):
        table.add_column(col)
    for name, row in result["recall"].items():
        variants = ", ".join(f"{k} {c}/{n}" for k, (c, n) in sorted(row["by_variant"].items()))
        survived = ", ".join(f"{k}: {c}/{n}" for k, (c, n) in sorted(row["by_compactions"].items(), key=lambda kv: int(kv[0])))
        table.add_row(name, f"{row['recall']:.2f}", str(row["n"]), str(row["stale"]), variants, survived)
    console.print(table)
    for c in result["comparisons"]:
        console.print(f"  {c['model']}: {c['a']} vs {c['b']}: [bold]{c['outcome']}[/bold] "
                      f"effect {c['effect']} interval {c['interval']}")
    console.print(f"\nUsage: {json.dumps(result['usage'], indent=1)}")
    if result.get("spend", {}).get("model_errors"):
        console.print(f"[bold red]Stopped: a model call failed[/bold red] ({result['spend']['model_errors'][0]}). Results are incomplete.")
        if result["spend"].get("failed_requests"):
            console.print(f"The failed request is saved in {result['spend']['failed_requests']}; inspect it there "
                          "rather than sending it again (a provider that flagged a prompt may flag the account).")
    if result.get("spend"):
        sp = result["spend"]
        console.print(f"Spent ${sp['total']:.2f} of ${sp['budget']:.2f} (estimate was ${sp['estimate']:.2f})"
                      + (" — [bold]stopped at the budget[/bold]" if sp["stopped_by_budget"] else ""))
    if out:
        console.print(f"Wrote {out}")


def _cheapest_models() -> List[str]:
    from datetime import date

    from app.registry import MODEL_REGISTRY
    from app.catalog import PriceBook, load_catalog, load_prices
    from app.services.compaction_eval import cheapest_models

    return cheapest_models(MODEL_REGISTRY, load_catalog(), PriceBook(load_prices(), date.today().isoformat()))


def _failures_path(prefix: str):
    """Where a run's failed requests are saved (gitignored)."""
    from pathlib import Path

    return Path(__file__).resolve().parents[1] / "experiments" / ".failures" / f"{prefix}.json"


def _catalog_synced():
    """When the committed model catalog was last synced (None: no catalog)."""
    from app.catalog.store import DEFAULT_CATALOG

    return json.loads(DEFAULT_CATALOG.read_text()).get("synced") if DEFAULT_CATALOG.exists() else None


def _replay_cache():
    """Replayed conversations with their summaries, reused across runs, keyed
    by the summarizer's catalog identity so a new model version replays anew."""
    from pathlib import Path

    from app.catalog import load_catalog
    from app.services import compaction_eval as ce

    return ce.ReplayCache(Path(__file__).resolve().parents[1] / "experiments" / ".replay-cache",
                          identity=ce.catalog_identity(load_catalog(), _catalog_synced()))


def _calibration_cache():
    """Today's calibration profiles, shared by --estimate and the run after it."""
    from datetime import date
    from pathlib import Path

    from app.services import compaction_eval as ce

    return ce.CalibrationCache(Path(__file__).resolve().parents[1] / "experiments" / ".calibration-cache.json",
                               date.today().isoformat())


def _planning_factor() -> float:
    """The cost margin learned from this project's past experiment runs."""
    from pathlib import Path

    from app.services import compaction_eval as ce

    return ce.planning_factor(ce.load_run_summaries(Path(__file__).resolve().parents[1] / "experiments" / "results"))


def _write_partial(out, prefix, options, results) -> None:
    """Save what has finished so far, so a stopped run keeps its completed conditions."""
    from pathlib import Path

    from app.services import compaction_eval as ce

    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps({"run": prefix, **options, "partial": True, "recall": ce.summarize_results(results),
                                     "usage": ce.usage_totals(results), "probes": ce.results_as_dicts(results)},
                                    ensure_ascii=False, indent=1))


def _print_estimate(est, budget) -> None:
    lines = [f"Estimated cost: ${est.total:.2f} (plan for up to ${est.high:.2f}, ×{est.factor} learned from past runs), "
             f"calibration already spent ${est.calibration:.2f}"]
    lines += [f"  {name}: ${cost:.2f}" + (f" ({est.summaries[name]:.0f} summaries)" if name in est.summaries else "")
              for name, cost in est.by_condition.items()]
    lines += ["  by model: " + ", ".join(f"{m} ${c:.2f}" for m, c in sorted(est.by_model.items(), key=lambda kv: -kv[1]))]
    if budget is not None:
        lines.append(f"  budget: ${budget:.2f}")
    typer.echo("\n".join(lines), err=True)


@app.command("constraint-eval")
def constraint_eval(
    seeds: int = typer.Option(3, "--seeds", help="Scenarios whose ordinary messages count as false positives."),
    format_output: str = _opt_format(),
):
    """How well the constraint detector behind `--keep constraints` finds
    the rules a person states: its catch rate on 15 phrasings with a marker
    word ("never", "must not") and 15 without ("leave the billing tables
    alone"), written before the detector, and how often it flags ordinary
    messages. A regex, so the numbers are about wording, not models; costs
    nothing (app/compaction/constraints.py)."""
    as_json = _check_format(format_output)
    from dataclasses import asdict

    from app.compaction import build_dense_scenario
    from app.compaction.constraints import measure_detector

    ordinary, planted = [], []
    for seed in range(seeds):
        scenario = build_dense_scenario(n_facts=24, exchanges=140, seed=seed)
        kinds = {f.key: f.kind for f in scenario.facts}
        for turn in scenario.turns:
            if turn.role != "user":
                continue
            if turn.fact_key and kinds.get(turn.fact_key) == "negation":
                planted.append(turn.text)
            elif not turn.fact_key:
                ordinary.append(turn.text)
    report = measure_detector(ordinary)
    from app.compaction import is_constraint

    negations = round(sum(map(is_constraint, planted)) / len(planted), 3) if planted else None
    result = {**asdict(report), "scenario_negations": negations, "scenario_negation_messages": len(planted)}
    if as_json:
        _emit_json(result)
        return
    console.print(f"Constraints with a marker word: caught {report.with_markers:.0%}")
    console.print(f"Constraints without one: caught {report.without_markers:.0%}")
    console.print(f"Scenario negations (\"we agreed not to use …\"): caught {negations:.0%} of {len(planted)}")
    console.print(f"Ordinary scenario messages flagged: {report.false_positives:.0%} of {report.ordinary_messages}")
    console.print(f"Ordinary remarks that use a marker word, flagged: {report.false_positives_with_markers:.0%}")
    for text in report.missed:
        console.print(f"  missed: {text}", markup=False)


@app.command("recall-eval")
def recall_eval(
    recalls: Optional[List[str]] = typer.Option(
        None, "--recall",
        help="Recall to measure (repeat): keyword, embedding (a local model; no API), and either with '+later' (also the newest later message about the same thing). Default: keyword, embedding.",
    ),
    questions: Optional[List[str]] = typer.Option(
        None, "--questions",
        help="How probes ask (repeat): direct (by the subject's name), indirect (by what it does), noshared (no term in common with anything planted). Default: all three.",
    ),
    facts: int = typer.Option(24, "--facts", help="Planted facts per scenario."),
    seeds: int = typer.Option(3, "--seeds", help="Scenarios (different filler and ordering)."),
    exchanges: int = typer.Option(140, "--exchanges", help="User/assistant pairs per scenario."),
    keep_verbatim: int = typer.Option(5, "--keep-verbatim", help="Newest turns a pruned call still sees (the app keeps 5)."),
    out: Optional[str] = typer.Option(None, "--out", help="Write the summary and every probe as JSON here."),
    format_output: str = _opt_format(),
):
    """What keyword and embedding recall bring back, with no language model:
    per probe, whether the planted turn came back, what else came with it,
    and whether a superseded value came back without the current one
    (app/compaction/recall_eval.py). Costs nothing."""
    as_json = _check_format(format_output)
    from app.compaction import EmbeddingRecall, KeywordRecall, build_dense_scenario, generate_facts, no_shared_words
    from app.compaction.recall_eval import measure

    recall_names = recalls or ["keyword", "embedding"]
    styles = questions or ["direct", "indirect", "noshared"]
    unknown = [r for r in recall_names if r.removesuffix("+later") not in ("keyword", "embedding")] + [
        q for q in styles if q not in ("direct", "indirect", "noshared")
    ]
    if unknown:
        from app.cli_display import print_error

        print_error(f"Unknown --recall or --questions: {', '.join(unknown)}")
        raise typer.Exit(2)

    from app.compaction import WithLaterMentions

    embedder = None
    recallers = []
    for name in recall_names:
        base = name.removesuffix("+later")
        if base == "keyword":
            recall = KeywordRecall()
        else:
            if embedder is None:
                from app.services import compaction_eval as ce
                from app.services import rag

                embedder = ce.cached_embedder(rag.get_embeddings().embed_documents)
            recall = EmbeddingRecall(embedder)
        recallers.append(WithLaterMentions(recall) if name.endswith("+later") else recall)

    results = {}
    for style in styles:
        scenarios = []
        for seed in range(seeds):
            planted = generate_facts(facts, seed=seed)
            if style == "noshared":
                planted = no_shared_words(planted)
            scenarios.append(build_dense_scenario(planted, exchanges=exchanges, seed=seed,
                                                  questions="direct" if style == "direct" else "indirect"))
        results[style] = measure(scenarios, recallers, keep_verbatim=keep_verbatim, label=style)
    document = {
        "options": {"recalls": recall_names, "questions": styles, "facts": facts, "seeds": seeds,
                    "exchanges": exchanges, "keep_verbatim": keep_verbatim},
        "results": results,
    }
    if out:
        from pathlib import Path

        Path(out).write_text(json.dumps(document, indent=2))
    if as_json:
        _emit_json({**document, "results": {k: {r: v["summary"] for r, v in res["recalls"].items()}
                                            for k, res in results.items()}})
        return
    from rich.table import Table

    table = Table(title=f"Recall with no model: {seeds} scenarios × {facts} facts, last {keep_verbatim} turns visible")
    for col in ("Questions", "Recall", "Hit rate", "Precision", "False pos./probe", "Stale", "Stale, no current",
                "Hit rate at 0 / 1 / 2+ shared terms"):
        table.add_column(col)
    fmt = lambda x: "—" if x is None else f"{x:.2f}"  # noqa: E731
    for style, res in results.items():
        for name, entry in res["recalls"].items():
            a, by = entry["summary"]["all"], entry["summary"]["by_overlap"]
            buckets = " / ".join(fmt(by.get(b, {}).get("hit_rate")) for b in ("0", "1", "2+"))
            table.add_row(style, name, fmt(a.get("hit_rate")), fmt(a.get("precision")),
                          fmt(a.get("false_positives_per_probe")), fmt(a.get("stale_rate")),
                          fmt(a.get("stale_without_current_rate")), buckets)
    console.print(table)


def _eval_scenarios(options) -> dict:
    """The conversations a compaction-eval run probes, from its options (as
    a results file records them)."""
    from app.compaction import build_dense_scenario, build_scenario, build_task_scenario

    seeds = range(options["seeds"])
    if options["scenario"] == "dense":
        if options.get("reasons"):
            from app.compaction import generate_facts, with_reasons

            return {str(s): build_dense_scenario(with_reasons(generate_facts(options["facts"], seed=s,
                                                                             variants=options["fact_variants"])),
                                                 exchanges=options["exchanges"], seed=s,
                                                 assistant_facts=options["assistant_facts"],
                                                 repeat_facts=options["repeat_facts"], questions=options["questions"],
                                                 asides=options["asides"])
                    for s in seeds}
        return {str(s): build_dense_scenario(n_facts=options["facts"], exchanges=options["exchanges"], seed=s,
                                             assistant_facts=options["assistant_facts"],
                                             variants=options["fact_variants"], repeat_facts=options["repeat_facts"],
                                             questions=options["questions"], asides=options["asides"])
                for s in seeds}
    if options["scenario"] == "task":
        return {str(s): build_task_scenario(exchanges=options["exchanges"], seed=s,
                                            assistant_facts=options["assistant_facts"], questions=options["questions"],
                                            later_subject=options["later_subject"])
                for s in seeds}
    return {str(s): build_scenario(exchanges=options["exchanges"], seed=s) for s in seeds}


def _audit_scenarios(seeds: int, questions: str) -> dict:
    """The conversations a scaffold audit probes."""
    from app.compaction import build_dense_scenario

    return {str(s): build_dense_scenario(n_facts=24, exchanges=140, seed=s, assistant_facts=0.5, questions=questions)
            for s in range(seeds)}


async def _run_compaction_eval(model_ids, options, min_effect, db_path, out, dry_run, budget=None, estimate_only=False):
    from datetime import datetime, timezone
    from itertools import combinations
    from pathlib import Path

    from app.compaction import (
        DetailedBrief,
        AllSubjects,
        HandoffBrief,
        SentenceRecall,
        EmbeddingRecall,
        GuidedRecall,
        IndexOnly,
        KeepUserMessages,
        KeywordRecall,
        StateAndIndex,
        LengthTarget,
        NeverCompact,
        ThresholdPolicy,
        fixed_tokens,
    )
    from app.llm import default_model_factory
    from app.services import compaction_eval as ce
    from app.services.arena import open_graph

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    # Experiment threads never touch the app's database.
    set_storage(replace(current_storage(), db_path=db_path))
    scenarios = _eval_scenarios(options)
    conditions = [ce.Condition("never", NeverCompact())] if options["baseline"] else []
    all_facts = [f for sc in scenarios.values() for f in sc.facts]
    factory = ce.EvalModelFactory(all_facts, inner=None if dry_run else default_model_factory(), scenarios=scenarios)
    from app.compaction import KeepConstraints

    retentions = {"recent": None, "user": KeepUserMessages(options["user_budget"]), "constraints": KeepConstraints()}
    bases = {"brief": None, "handoff": HandoffBrief(), "state": StateAndIndex(), "index": IndexOnly(), "allsubjects": AllSubjects()}
    recallers = {"none": None, "keyword": KeywordRecall()}
    if "embedding" in options["recalls"]:
        from app.services import rag

        recallers["embedding"] = EmbeddingRecall(ce.cached_embedder(rag.get_embeddings().embed_documents))
    recall_choices = [r for r in options["recalls"] or ["none"] if r != "guided"]
    if "guided" in options["recalls"]:
        for model in options["rewriters"]:
            guided = GuidedRecall(ce.model_rewriter(factory, model))
            if len(options["rewriters"]) > 1:  # one model keeps the historical name
                guided.name = f"guided-{model}"
            recallers[guided.name] = guided
            recall_choices.append(guided.name)
    if "sentences" in options["excerpts"]:
        narrowed = []
        for rec in recall_choices:
            if recallers[rec] is not None:
                wrapped = SentenceRecall(recallers[rec])
                recallers[wrapped.name] = wrapped
                narrowed.append(wrapped.name)
        keep_whole = "message" in options["excerpts"]
        recall_choices = [r for r in recall_choices if keep_whole or recallers[r] is None] + narrowed
    for t in options["thresholds"]:
        for summarizer in options["summarizers"] or [None]:
            for length in options["lengths"] or [None]:
                for keep in options["keeps"] or ["recent"]:
                    for base in options["instructions"] or ["brief"]:
                        for rec in recall_choices:
                            name = (f"t{t}" + (f"-{summarizer}" if summarizer else "") + (f"-len{length}" if length else "")
                                    + (f"-keep{retentions[keep].name}" if retentions[keep] else "")
                                    + (f"-{base}" if bases[base] else "")
                                    + (f"-recall{recallers[rec].name}" if recallers[rec] else ""))
                            instruction = bases[base]
                            if length:
                                instruction = LengthTarget(length, base=instruction or DetailedBrief())
                            conditions.append(ce.Condition(name, ThresholdPolicy(fixed_tokens(t), name=name), summarizer,
                                                           instruction, retentions[keep], recallers[rec]))

    prefix = "compaction-eval-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    grid = ce.run_live_grid if options["compaction"] == "live" else ce.run_grid
    prices = None
    if not dry_run:
        from app.catalog import PriceBook, load_prices

        prices = PriceBook(load_prices(), datetime.now(timezone.utc).date().isoformat())
    async with open_graph() as graph_app:
        run = await ce.run_budgeted(
            graph_app, scenarios, model_ids, conditions, factory, prices=prices, budget=budget,
            estimate_only=estimate_only, grid=grid, sample_tokens=max(options["thresholds"]),
            concurrency=options["concurrency"], prefix=prefix, on_estimate=lambda e: _print_estimate(e, budget),
            on_progress=(lambda rs: _write_partial(out, prefix, options, rs)) if out else None,
            factor=_planning_factor(), calibration_cache=_calibration_cache(),
            replay_cache=None if dry_run else _replay_cache(),
        )
    if estimate_only:
        e = run.estimate
        return {"estimate": {"total": round(e.total, 2), "high": round(e.high, 2), "by_condition": e.by_condition,
                             "by_model": e.by_model, "summaries": e.summaries, "calibration": round(e.calibration, 3)}}
    results = run.results

    comparisons = []
    for model_id in model_ids:
        mine = [r for r in results if r.model == model_id]
        for a, b in combinations([c.name for c in conditions], 2):
            verdict = ce.compare_conditions(mine, a, b, min_effect=min_effect)
            comparisons.append({
                "model": model_id,
                "a": a,
                "b": b,
                "outcome": verdict.outcome.value,
                "effect": None if verdict.effect is None else round(verdict.effect, 3),
                "interval": None if verdict.interval is None else [round(x, 3) for x in verdict.interval],
                "reason": verdict.reason,
            })
    summary = {
        "run": prefix,
        "models": list(model_ids),
        **options,
        "dry_run": dry_run,
        "recall": ce.summarize_results(results),
        "comparisons": comparisons,
        "usage": ce.usage_totals(results),
    }
    if run.spend:
        summary["spend"] = ce.spend_summary(run, budget)
        failures = ce.write_failures(run.spend, _failures_path(run.prefix))
        if failures:
            summary["spend"]["failed_requests"] = failures
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(json.dumps({**summary, "probes": ce.results_as_dicts(results)}, ensure_ascii=False, indent=1))
    return summary


# ─── SCAFFOLD-AUDIT Command ─────────────────────────────────────


@app.command("scaffold-audit")
def scaffold_audit_cmd(
    budget: Optional[float] = typer.Option(None, "--budget", help="Hard spending cap in USD (required to run)."),
    estimate_only: bool = typer.Option(False, "--estimate", help="Only estimate the cost and exit."),
    report: bool = typer.Option(False, "--report", help="Show the latest verdicts and whether they are stale; no API calls."),
    models: Optional[List[str]] = typer.Option(None, "--models", "-m", help="Answering models (repeat). Default: the cheapest offered per provider, plus the strict oracle."),
    only: Optional[List[str]] = typer.Option(None, "--scaffold", help="Audit only these scaffolds (repeat)."),
    threshold: int = typer.Option(8000, "--threshold", "-t", help="Compaction threshold in tokens."),
    seeds: int = typer.Option(2, "--seeds", help="Conversations per condition."),
    questions: str = typer.Option("direct", "--questions", help="direct or indirect probes."),
    min_effect: float = typer.Option(0.1, "--min-effect", help="Smallest recall difference that matters."),
    db: str = typer.Option("experiments/audit.sqlite", "--db", help="Database for audit threads."),
    rescore: Optional[str] = typer.Option(None, "--rescore", help="Judge a recorded audit run (experiments/audit/runs/*.json) again within sibling-value bounds. No API calls; nothing is appended to the history."),
    format_output: str = typer.Option("rich", "--format", "-f", help=FORMAT_HELP),
):
    """
    [bold]🧹 Scaffold audit[/bold] — Does each piece of context scaffolding still beat its baseline?

    Every mechanism between the conversation and the model (compaction, the
    verbatim window, candidate instructions and recall) is compared, paired,
    against going without it on the current models. Verdicts (keep, retire,
    harmful, inconclusive, no_headroom) are appended to experiments/audit/history.jsonl.
    """
    from app.services import scaffold_audit as sa

    as_json = _check_format(format_output)
    if rescore:
        _rescore_audit(rescore, min_effect, as_json)
        return
    _load_env()  # the report compares against the recall model the keys select
    if report:
        _scaffold_report(as_json)
        return
    if budget is None and not estimate_only:
        _fail("a real audit needs --budget (USD); use --estimate to see what it would cost", as_json)
    from app.services.compaction_eval import STRICT_ORACLE

    # The strict oracle always runs; naming it again must not count it twice.
    model_ids = list(dict.fromkeys([*(models or _cheapest_models()), STRICT_ORACLE]))
    _validate_models([m for m in model_ids if m != STRICT_ORACLE], as_json)
    result = _run(_run_scaffold_audit(model_ids, only, threshold, seeds, questions, min_effect, db, budget, estimate_only), as_json)
    if as_json or estimate_only:
        if as_json:
            _emit_json(result)
        return
    from rich.table import Table

    table = Table(title="Scaffold audit", box=None)
    for col in ("scaffold", "model", "without", "with", "effect", "verdict"):
        table.add_column(col)
    for r in result["records"]:
        table.add_row(r["scaffold"] + ("" if r["active"] else " (candidate)"), r["model"], f"{r['baseline_recall']:.2f}",
                      f"{r['scaffold_recall']:.2f}", f"{r['effect']:+.2f} {r['interval']}", f"[bold]{r['verdict']}[/bold]")
    console.print(table)
    sp = result.get("spend") or {}
    console.print(f"Spent ${sp.get('total', 0):.2f} of ${budget:.2f}; appended to {sa.DEFAULT_HISTORY}")


def _scaffold_report(as_json: bool) -> None:
    from app.services import scaffold_audit as sa
    from app.services.graph import default_summarizer
    from app.services.recall import default_recall_model

    history = sa.load_history()
    stale = sa.staleness(history, summarizer=default_summarizer(), catalog_synced=_catalog_synced(),
                         recall_model=default_recall_model())
    rows = list(sa.latest(history).values())
    if as_json:
        _emit_json({"stale": stale, "latest": rows})
        return
    for r in rows:
        console.print(f"  {r['date']}  {r['scaffold']:20s} {r['model']:28s} {r['verdict']:12s} "
                      f"{r['baseline_recall']:.2f} → {r['scaffold_recall']:.2f}")
    console.print(f"[yellow]Stale:[/yellow] {stale}" if stale else "Verdicts are current.")


# recorded: as stored; lower / upper: sibling-value answers left out / counted
# correct; unaffected: only probes answered before any summary was written
# while their branch was being probed (sibling-value answers left out).
BOUNDS = ("recorded", "lower", "upper", "unaffected")


def _bounded(results, scenarios):
    """Stored results as recorded and within the sibling-value bounds."""
    from app.services import compaction_eval as ce

    report = ce.sibling_report(results, scenarios)
    return report, {"recorded": results, "lower": report["lower"], "upper": report["upper"],
                    "unaffected": report["unaffected"]}


def _fraction(cell) -> str:
    return f"{cell[0]}/{cell[1]}"


def _rescore_eval(path: str, min_effect: float, as_json: bool) -> None:
    """Sibling-value bounds for a compaction-eval results file."""
    from itertools import combinations
    from pathlib import Path

    from app.services import compaction_eval as ce

    data = json.loads(Path(path).read_text())
    # Files from before the scenario option (pilot 1) used the basic scenario.
    options = {"scenario": "basic", "facts": 24, "exchanges": 140, "assistant_facts": 0.0, "fact_variants": ["plain", "distractor", "update"],
               "repeat_facts": False, "questions": "direct", "asides": False, "reasons": False, "later_subject": "unknown",
               **data}
    results = ce.results_from_dicts(data["probes"])
    report, arms = _bounded(results, _eval_scenarios(options))
    conditions = list(dict.fromkeys(r.condition for r in results))
    comparisons = []
    for model in dict.fromkeys(r.model for r in results):
        for a, b in combinations(conditions, 2):
            row = {"model": model, "a": a, "b": b}
            for bound in BOUNDS:
                v = ce.compare_conditions([r for r in arms[bound] if r.model == model], a, b, min_effect=min_effect)
                row[bound] = {"outcome": v.outcome.value, "effect": None if v.effect is None else round(v.effect, 3),
                              "interval": None if v.interval is None else [round(x, 3) for x in v.interval]}
            comparisons.append(row)
    out = {"run": data.get("run"), "cells": report["cells"], "flagged": report["flagged"], "comparisons": comparisons}
    if as_json:
        _emit_json(out)
        return
    from rich.table import Table

    table = Table(title=f"Sibling-value rescore of {data.get('run')}", box=None)
    for col in ("condition / model", "recorded", "lower", "upper", "unaffected", "earlier / later sibling",
                "summaries while probing"):
        table.add_column(col)
    for cell, c in report["cells"].items():
        table.add_row(cell, _fraction(c["recorded"]), _fraction(c["lower"]), _fraction(c["upper"]),
                      _fraction(c["unaffected"]),
                      f"{c['earlier_sibling']} / {c['later_sibling']}", str(c["summaries_during_probing"]))
    console.print(table)
    flips = [c for c in comparisons if len({c[b]["outcome"] for b in BOUNDS}) > 1]
    console.print(f"\nComparisons whose outcome depends on the bound ({len(flips)} of {len(comparisons)}):")
    for c in flips:
        console.print(f"  {c['model']}: {c['a']} vs {c['b']}: " + ", ".join(
            f"{b} {c[b]['outcome']} {c[b]['effect']} {c[b]['interval']}" for b in BOUNDS))


def _rescore_audit(path: str, min_effect: float, as_json: bool) -> None:
    """A recorded audit run judged again (current verdict rules) as recorded
    and within the sibling-value bounds. Reads the history; never writes it."""
    from pathlib import Path

    from app.services import compaction_eval as ce
    from app.services import scaffold_audit as sa

    run = json.loads(Path(path).read_text())
    setup = run.get("setup") or next(
        ({k: r[k] for k in ("threshold", "seeds", "questions")} for r in sa.load_history() if r.get("run") == run["run"]),
        None)
    if setup is None:
        _fail(f"{run['run']} is not in {sa.DEFAULT_HISTORY} and its file records no setup", as_json)
    results = ce.results_from_dicts(run["probes"])
    report, arms = _bounded(results, _audit_scenarios(setup["seeds"], setup["questions"]))
    scaffolds = sa.scaffolds_for_records(run["records"], setup["threshold"])
    models = list(dict.fromkeys(r["model"] for r in run["records"]))
    judged = {b: {(r["scaffold"], r["model"]): r for r in sa.audit(arms[b], scaffolds, models, min_effect=min_effect)}
              for b in BOUNDS}
    rows = []
    for rec in run["records"]:
        key = (rec["scaffold"], rec["model"])
        rows.append({"scaffold": rec["scaffold"], "model": rec["model"],
                     "as_recorded": {k: rec[k] for k in ("baseline_recall", "scaffold_recall", "verdict")},
                     **{b: {k: judged[b][key][k] for k in ("baseline_recall", "scaffold_recall", "n", "outcome", "effect",
                                                            "interval", "verdict")}
                        for b in BOUNDS if key in judged[b]}})
    out = {"run": run["run"], "setup": setup, "rows": rows, "cells": report["cells"], "flagged": report["flagged"]}
    if as_json:
        _emit_json(out)
        return
    from rich.table import Table

    table = Table(title=f"Rescored audit {run['run']} (verdicts under today's rules)", box=None)
    for col in ("scaffold", "model", "as recorded", "rejudged", "lower", "upper", "unaffected (n)"):
        table.add_column(col)

    def show(x, n=False):
        if not x:
            return "-"
        return f"{x['baseline_recall']:.2f} → {x['scaffold_recall']:.2f} {x['verdict']}" + (f" ({x['n']})" if n else "")

    for r in rows:
        table.add_row(r["scaffold"], r["model"], show(r["as_recorded"]), show(r.get("recorded")),
                      show(r.get("lower")), show(r.get("upper")), show(r.get("unaffected"), n=True))
    console.print(table)
    console.print("\nSibling-value answers (earlier / later sibling) and summaries written while probing:")
    disturbed = [(cell, c) for cell, c in report["cells"].items()
                 if c["earlier_sibling"] or c["later_sibling"] or c["summaries_during_probing"]]
    for cell, c in disturbed:
        console.print(f"  {cell}: {c['earlier_sibling']} / {c['later_sibling']}, {c['summaries_during_probing']} summaries")
    if not disturbed:
        console.print("  none")


async def _run_scaffold_audit(model_ids, only, threshold, seeds, questions, min_effect, db_path, budget, estimate_only):
    from datetime import datetime, timezone
    from pathlib import Path

    from app.catalog import PriceBook, load_prices
    from app.llm import default_model_factory
    from app.services import compaction_eval as ce
    from app.services import scaffold_audit as sa
    from app.services.arena import open_graph
    from app.services.graph import default_summarizer
    from app.services.recall import default_history_recall, default_recall_model

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    set_storage(replace(current_storage(), db_path=db_path))
    scenarios = _audit_scenarios(seeds, questions)
    factory = ce.EvalModelFactory([f for sc in scenarios.values() for f in sc.facts], inner=default_model_factory(),
                                  scenarios=scenarios)
    # The recall the app itself attaches, built through the same function.
    recall = default_history_recall(factory)
    from app.registry import SUMMARIZER_MODELS
    from app.llm.factory import has_credentials

    others = [m for m in SUMMARIZER_MODELS if m != default_summarizer() and has_credentials(m)]
    scaffolds = [s for s in sa.app_scaffolds(threshold, recall=recall, other_summarizers=others)
                 if not only or s.name in only]
    if not scaffolds:
        raise ValueError(f"no such scaffold; choose from {', '.join(s.name for s in sa.app_scaffolds(threshold))}")
    prices = PriceBook(load_prices(), datetime.now(timezone.utc).date().isoformat())
    prefix = "scaffold-audit-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    async with open_graph() as graph_app:
        run = await ce.run_budgeted(graph_app, scenarios, model_ids, sa.conditions_for(scaffolds), factory,
                                    prices=prices, budget=budget, estimate_only=estimate_only,
                                    sample_tokens=threshold, prefix=prefix,
                                    on_estimate=lambda e: _print_estimate(e, budget), factor=_planning_factor(),
                                    calibration_cache=_calibration_cache(), replay_cache=_replay_cache())
    if estimate_only:
        return {"estimate": round(run.estimate.total, 2), "high": round(run.estimate.high, 2)}
    records = sa.audit(run.results, scaffolds, model_ids, min_effect=min_effect)
    spend = ce.spend_summary(run, budget)
    if spend and spend["model_errors"]:
        failures = ce.write_failures(run.spend, _failures_path(prefix))
        raise ValueError(
            f"a model call failed, audit not recorded: {spend['model_errors'][0]}. "
            f"Spent ${spend['total']:.2f} of ${budget:.2f}."
            + (f" The failed request is saved in {failures}; inspect it there rather than sending it again."
               if failures else "")
        )
    # Every probe, so a verdict can be traced to the answers behind it.
    runs_dir = sa.DEFAULT_HISTORY.parent / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    setup = {"threshold": threshold, "seeds": seeds, "questions": questions}
    (runs_dir / f"{prefix}.json").write_text(json.dumps({"run": prefix, "setup": setup, "records": records, "spend": spend,
                                                         "probes": ce.results_as_dicts(run.results)},
                                                        ensure_ascii=False, indent=1))
    sa.append_history(records, {"run": prefix, "summarizer": default_summarizer(), "recall_model": default_recall_model(),
                                "threshold": threshold,
                                "seeds": seeds, "questions": questions, "cost": spend["total"] if spend else None})
    return {"run": prefix, "records": records, "spend": spend}


if __name__ == "__main__":
    app()
