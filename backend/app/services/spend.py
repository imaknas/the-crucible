"""What the model calls recorded in the database cost, by the project that
made them (services/caller.py), by model or by day: `crucible spend`.

Reads every reply (answers, syntheses, debate rounds and maps, with the
calls made for each: summaries, document grading, recall) and every stored
call (peer reviews, issue checks, a debate's agreement judge). Calls whose
results aren't stored (a checklist's component list, a branch summary) and
stopped or failed calls (no usage reported) aren't here. A call recorded
before callers were, or by a process that didn't say, has caller None.
"""

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from app.core import database as db
from app.services.metrics import HELPERS_KEY, message_metrics, snapshot_day, usage_summary
from app.services.runs import CALLER_KEY, CALLER_SESSION_KEY, CALLER_SOURCE_KEY

GROUPINGS: Dict[str, Callable[[Mapping[str, Any]], Optional[str]]] = {
    "caller": lambda c: c["caller"],
    "session": lambda c: c["session"],
    "model": lambda c: c["model"],
    "day": lambda c: c["day"],
}


def _call(caller, source, session, model, day, kind, cost, unpriced, input_tokens, output_tokens,
          on_plan: bool = False, plan_value: Optional[float] = None) -> Dict[str, Any]:
    return {"caller": caller, "source": source if caller else None, "session": session if caller else None, "model": model, "day": day, "kind": kind,
            "cost_usd": cost, "unpriced": unpriced, "input_tokens": input_tokens or 0, "output_tokens": output_tokens or 0,
            "on_plan": on_plan, "plan_value_usd": plan_value or 0.0}


def _stored(entry: Mapping[str, Any], day: Optional[str], kind: str, caller: Optional[str] = None,
            source: Optional[str] = None, session: Optional[str] = None) -> Dict[str, Any]:
    u = usage_summary([entry], day=day)
    if "caller" in entry:
        caller, source, session = entry["caller"], entry.get("caller_source"), entry.get("caller_session")
    return _call(caller, source, session, entry.get("model"), day, entry.get("kind") or kind,
                 u["cost_usd"], u["unpriced"], u["input_tokens"], u["output_tokens"])


async def recorded_calls(graph_app) -> List[Dict[str, Any]]:
    """Every priced model call the database records: {caller, session, model, day,
    kind, cost_usd (None: no known price), unpriced, input_tokens,
    output_tokens, on_plan (written on a subscription, llm/plans.py, so cost_usd is 0),
    plan_value_usd (what the API key would have been billed for it)}."""
    from app.services.tree import load_thread_states

    calls: List[Dict[str, Any]] = []
    for thread_id in db.checkpointed_thread_ids():
        try:
            states = await load_thread_states(graph_app, thread_id)
        except Exception:
            continue
        seen = set()
        # Oldest first: a reply's first checkpoint is its run's.
        for state in reversed(states):
            messages = (state.values or {}).get("messages") or []
            if not messages or getattr(messages[-1], "type", "") != "ai":
                continue
            msg = messages[-1]
            if msg.id in seen:
                continue
            seen.add(msg.id)
            day = snapshot_day(state)
            caller = (state.metadata or {}).get(CALLER_KEY)
            source = (state.metadata or {}).get(CALLER_SOURCE_KEY) or None
            session = (state.metadata or {}).get(CALLER_SESSION_KEY) or None
            m = message_metrics(msg, day=day)
            if m and m.get("input_tokens") is not None:
                calls.append(_call(caller, source, session, getattr(msg, "name", None) or state.values.get("active_peer"), day,
                                   "reply", m["cost_usd"], int(m["cost_usd"] is None),
                                   m["input_tokens"], m["output_tokens"], bool(m.get("paid_by")), m.get("api_price_usd")))
            for entry in (msg.additional_kwargs or {}).get(HELPERS_KEY) or []:
                calls.append(_stored(entry, day, "helper", caller, source, session))
    for kind, _thread, record in db.stored_call_records():
        stored = record.get("calls") or {}
        calls.extend(_stored(e, stored.get("day"), kind) for e in stored.get("calls") or [])
    for session in db.list_debate_sessions():
        for rnd in (session.get("judge_calls") or {}).values():
            calls.extend(_stored(e, rnd.get("day"), "agreement judge") for e in rnd.get("calls") or [])
    return calls


def spend(calls: Iterable[Mapping[str, Any]], by: str = "caller", since: Optional[str] = None,
          renames: Optional[Mapping[str, str]] = None) -> List[Dict[str, Any]]:
    """The calls summed per ``by`` (caller, session, model or day), most spent first:
    [{key, calls, cost_usd, unpriced, input_tokens, output_tokens, sources}],
    with ``plan_calls`` and ``plan_value_usd`` for those a subscription paid,
    ``sources`` saying where the callers came from (platform, configured,
    web; None for unknown).
    ``since`` (YYYY-MM-DD) leaves out calls made before that day;
    by session, a row also names its ``caller``;
    ``renames`` ({old: new}) counts a renamed project's calls under its name now."""
    if by not in GROUPINGS:
        raise ValueError(f"Group by one of {', '.join(GROUPINGS)}.")
    key = GROUPINGS[by]
    rows: Dict[Any, Dict[str, Any]] = {}
    for c in calls:
        if since and (c["day"] or "") < since:
            continue
        caller = (renames or {}).get(c["caller"], c["caller"])
        k = caller if by == "caller" else key(c)
        # A project's calls with no session known are a row of their own.
        group = (caller, k) if by == "session" else k
        row = rows.setdefault(group, {"key": k, **({"caller": caller} if by == "session" else {}), "calls": 0, "cost_usd": 0.0, "unpriced": 0,
                                  "input_tokens": 0, "output_tokens": 0, "plan_calls": 0, "plan_value_usd": 0.0, "sources": []})
        if c.get("source") not in row["sources"]:
            row["sources"].append(c.get("source"))
        row["calls"] += 1
        row["plan_calls"] += int(c.get("on_plan") or 0)
        row["plan_value_usd"] += c.get("plan_value_usd") or 0.0
        row["cost_usd"] += c["cost_usd"] or 0.0
        row["unpriced"] += c["unpriced"]
        row["input_tokens"] += c["input_tokens"]
        row["output_tokens"] += c["output_tokens"]
    return sorted(rows.values(), key=lambda r: -r["cost_usd"])
