"""What each provider billed against what the app recorded, per UTC day:
`crucible spend --reconcile`.

The recorded side is services/spend.recorded_calls, priced from the hand-kept
price list; the billed side is each provider's own usage API (app/billing).
A gap is what to look into, not an error: calls the app never recorded
(stopped, failed, lost, run elsewhere with the same key), prices the list
lacks, or a provider's report that covers more than this app (Anthropic's
organization, Google's Cloud project). A provider that can't be read is
reported with its reason, never left out.
"""

import asyncio
import dataclasses
import datetime as dt
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Union

from app.billing import Bill, BillingSource, Unconfigured
from app.registry import FAMILY_META, family_of


async def _bill(source: Union[BillingSource, Unconfigured], since: dt.date, until: dt.date) -> Dict[str, Any]:
    if isinstance(source, Unconfigured):
        return {"family": source.family, "status": "not configured", "reason": source.reason}
    try:
        bill: Bill = await source.bill(since, until)
    except Exception as e:  # a provider's refusal is the answer for that provider
        return {"family": source.family, "status": "unavailable", "reason": str(e) or type(e).__name__}
    return {"status": "ok", "reason": None, **dataclasses.asdict(bill)}


async def gather_bills(sources: Sequence[Union[BillingSource, Unconfigured]], since: dt.date,
                       until: dt.date) -> List[Dict[str, Any]]:
    """Every provider's bill, read side by side."""
    return list(await asyncio.gather(*(_bill(s, since, until) for s in sources)))


def compare(bills: Iterable[Mapping[str, Any]], calls: Iterable[Mapping[str, Any]], since: dt.date,
            until: dt.date) -> List[Dict[str, Any]]:
    """Per provider: its bill's status, scope, items and notes, and per day
    {day, billed_usd, recorded_usd, diff_usd, billed_requests, recorded_calls}
    with the same totals over the range. ``billed_usd`` and
    ``billed_requests`` are None where the provider gave no figure."""
    first, last = since.isoformat(), (until - dt.timedelta(days=1)).isoformat()
    recorded: Dict[str, Dict[str, List[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    for c in calls:
        day = c.get("day") or ""
        # What the ChatGPT plan paid is on no API bill.
        if not first <= day <= last or c.get("on_plan"):
            continue
        cell = recorded[family_of(c.get("model")) or "unknown"][day]
        cell[0] += c.get("cost_usd") or 0.0
        cell[1] += 1
    out = []
    by_family = {b["family"]: b for b in bills}
    for family in list(FAMILY_META) + sorted(set(recorded) - set(FAMILY_META)):
        bill = by_family.get(family, {"family": family, "status": "not configured", "reason": "no usage source"})
        days = []
        for i in range((until - since).days):
            day = (since + dt.timedelta(days=i)).isoformat()
            billed = (bill.get("days") or {}).get(day) or {}
            usd, count = recorded[family].get(day, (0.0, 0))
            billed_usd = billed.get("cost_usd") if bill["status"] == "ok" else None
            days.append({"day": day, "billed_usd": billed_usd, "recorded_usd": usd,
                         "diff_usd": None if billed_usd is None else billed_usd - usd,
                         "billed_requests": billed.get("requests") if bill["status"] == "ok" else None,
                         "recorded_calls": int(count)})
        out.append({
            "family": family, "status": bill["status"], "reason": bill.get("reason"), "scope": bill.get("scope"),
            "notes": bill.get("notes") or [], "items": bill.get("items") or [], "days": days,
            "total": _total(days),
        })
    return out


def _sum(values: List[Optional[float]]) -> Optional[float]:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _total(days: List[Dict[str, Any]]) -> Dict[str, Any]:
    billed = _sum([d["billed_usd"] for d in days])
    recorded = sum(d["recorded_usd"] for d in days)
    # Over the days the provider gave a figure for, so a missing day doesn't read as a saving.
    compared = sum(d["recorded_usd"] for d in days if d["billed_usd"] is not None)
    return {"billed_usd": billed, "recorded_usd": recorded,
            "diff_usd": None if billed is None else billed - compared,
            "billed_requests": _sum([d["billed_requests"] for d in days]),
            "recorded_calls": sum(d["recorded_calls"] for d in days)}
