"""`crucible spend --reconcile`: each provider's own bill (app/billing),
read from canned API answers, set against the recorded calls."""

import datetime as dt
import json

import httpx
import pytest

from app.billing import AnthropicBilling, GoogleBilling, OpenAIBilling, Unconfigured, XAIBilling, sources_from_env
from app.billing.sources import BillingError
from app.services.reconcile import compare, gather_bills

SINCE, UNTIL = dt.date(2026, 12, 4), dt.date(2026, 12, 6)


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _series(group, points):
    return {"group": group, "dataPoints": [{"timestamp": f"{d}T00:00:00Z", "values": v} for d, v in points]}


@pytest.mark.asyncio
async def test_xai_bills_the_apps_own_key_per_day():
    seen = {}

    def handler(request):
        if request.url.host == "api.x.ai":
            assert request.headers["Authorization"] == "Bearer inference"
            return httpx.Response(200, json={"team_id": "team", "api_key_id": "key-1"})
        seen["body"] = json.loads(request.content)
        assert request.url.path == "/v1/billing/teams/team/usage"
        assert request.headers["Authorization"] == "Bearer management"
        return httpx.Response(200, json={"timeSeries": [
            # usd, tokens, billing items: a request counts once per unit type.
            _series(["API grok-4.7", "Prompt text tokens"], [("2026-12-04", [1.0, 500_000, 3]), ("2026-12-05", [0, 0, 0])]),
            _series(["API grok-4.7", "Completion text tokens"], [("2026-12-04", [0.5, 80_000, 3]), ("2026-12-05", [0, 0, 0])]),
            _series(["API grok-4.7", "Web searches"], [("2026-12-04", [0.05, 10, 2]), ("2026-12-05", [0, 0, 0])]),
        ]})

    async with _client(handler) as http:
        bill = await XAIBilling("management", "inference", http).bill(SINCE, UNTIL)
    assert seen["body"]["analyticsRequest"]["filters"] == ["api_key_id:key-1"]
    assert seen["body"]["analyticsRequest"]["timeRange"] == {
        "startTime": "2026-12-04 00:00:00", "endTime": "2026-12-06 00:00:00", "timezone": "Etc/GMT"}
    assert bill.scope == "API key key-1"
    assert bill.days["2026-12-04"] == {"cost_usd": pytest.approx(1.55), "requests": 3}
    assert bill.days["2026-12-05"] == {"cost_usd": 0, "requests": 0}
    assert bill.items[0] == {"item": "grok-4.7, Prompt text tokens", "cost_usd": 1.0, "quantity": 500_000, "unit": "tokens"}
    assert bill.items[-1]["unit"] == "searches"


@pytest.mark.asyncio
async def test_openai_bills_the_project_the_apps_key_belongs_to():
    key = "sk-proj-abcdefgh" + "x" * 100 + "wxyz"
    asked = []

    def handler(request):
        path, params = request.url.path, dict(request.url.params)
        assert request.headers["Authorization"] == "Bearer admin"
        asked.append((path, params))
        if path.endswith("/projects"):
            return httpx.Response(200, json={"data": [{"id": "proj_other", "name": "Other"},
                                                      {"id": "proj_app", "name": "The Crucible"}], "has_more": False})
        if path.endswith("/proj_other/api_keys"):
            return httpx.Response(200, json={"data": [{"redacted_value": "sk-proj-*****1234"}], "has_more": False})
        if path.endswith("/proj_app/api_keys"):
            return httpx.Response(200, json={"data": [{"redacted_value": "sk-proj-*****wxyz"}], "has_more": False})
        assert params["project_ids"] == "proj_app"
        start = int(params["start_time"])
        if path.endswith("/costs"):
            if "page" not in params:  # two pages
                return httpx.Response(200, json={"data": [{"start_time": start, "results": [
                    {"line_item": "gpt-6.2-sol, input", "amount": {"value": 0.25}}]}],
                    "has_more": True, "next_page": "p2"})
            return httpx.Response(200, json={"data": [{"start_time": start + 86400, "results": [
                {"line_item": "web search tool calls", "amount": {"value": 0.44}, "quantity": 44}]}],
                "has_more": False, "next_page": None})
        return httpx.Response(200, json={"data": [{"start_time": start, "results": [
            {"model": "gpt-6.2-sol", "num_model_requests": 5}]}], "has_more": False})

    async with _client(handler) as http:
        bill = await OpenAIBilling("admin", key, http).bill(SINCE, UNTIL)
    assert bill.scope == "project The Crucible"
    assert bill.days == {"2026-12-04": {"cost_usd": 0.25, "requests": 5}, "2026-12-05": {"cost_usd": 0.44, "requests": 0}}
    assert {i["item"]: i["quantity"] for i in bill.items}["web search tool calls"] == 44


@pytest.mark.asyncio
async def test_openai_says_so_when_no_project_holds_the_key():
    def handler(request):
        if request.url.path.endswith("/projects"):
            return httpx.Response(200, json={"data": [{"id": "proj_other"}], "has_more": False})
        return httpx.Response(200, json={"data": [{"redacted_value": "sk-proj-*****1234"}], "has_more": False})

    async with _client(handler) as http:
        with pytest.raises(BillingError, match="no project"):
            await OpenAIBilling("admin", "sk-proj-abcdefghwxyz", http).bill(SINCE, UNTIL)


@pytest.mark.asyncio
async def test_anthropic_reports_cents_and_a_refusal_in_its_own_words():
    def handler(request):
        assert request.headers["x-api-key"] == "admin"
        return httpx.Response(200, json={"data": [{"starting_at": "2026-12-04T00:00:00Z", "results": [
            {"description": "Claude Sonnet 5.5 Usage - Input Tokens", "amount": "123.45"}]}], "has_more": False})

    async with _client(handler) as http:
        bill = await AnthropicBilling("admin", http).bill(SINCE, UNTIL)
    assert bill.days["2026-12-04"] == {"cost_usd": pytest.approx(1.2345), "requests": None}

    def refuse(_request):
        return httpx.Response(403, json={"type": "error", "error": {"type": "permission_error",
                                                                     "message": "Missing permissions."}})

    async with _client(refuse) as http:
        with pytest.raises(BillingError, match="403: Missing permissions"):
            await AnthropicBilling("not-admin", http).bill(SINCE, UNTIL)


def _google(tables, rows=(), first=None):
    def handler(request):
        assert request.headers["Authorization"] == "Bearer token"
        if request.url.host == "monitoring.googleapis.com":
            assert dict(request.url.params)["interval.endTime"] == "2026-12-06T00:00:00Z"

            def series(method, code, points):
                return {"resource": {"labels": {"method": method}}, "metric": {"labels": {"response_code_class": code}},
                        "points": [{"interval": {"endTime": end}, "value": {"int64Value": str(n)}} for end, n in points]}
            gen = "google.ai.generativelanguage.v1beta.GenerativeService.StreamGenerateContent"
            interactions = "google.learning.gemini.api.interactions.v1beta.InteractionsService"
            return httpx.Response(200, json={"timeSeries": [
                # Periods end at UTC midnight: the one ending 12-05 is 12-04.
                series(gen, "2xx", [("2026-12-05T00:00:00Z", 7), ("2026-12-06T00:00:00Z", 3)]),
                series(f"{interactions}.CreateInteractionHttp", "2xx", [("2026-12-05T00:00:00Z", 2)]),
                series(f"{interactions}.DeleteInteractionHttp", "2xx", [("2026-12-05T00:00:00Z", 2)]),
                series(gen, "4xx", [("2026-12-05T00:00:00Z", 2)]),
                series("google.ai.generativelanguage.v1beta.ModelService.ListModels", "2xx", [("2026-12-05T00:00:00Z", 40)]),
            ]})
        if request.url.path.endswith("/tables"):
            return httpx.Response(200, json={"tables": [{"tableReference": {"tableId": t}} for t in tables]})
        body = json.loads(request.content)
        if "MIN(usage_start_time)" in body["query"]:
            return httpx.Response(200, json={"jobComplete": True, "rows": [{"f": [{"v": first}]}]})
        assert {p["name"] for p in body["queryParameters"]} == {"project", "since", "until"}
        return httpx.Response(200, json={"jobComplete": True, "rows": [{"f": [{"v": v} for v in r]} for r in rows]})
    return handler


@pytest.mark.asyncio
async def test_google_counts_requests_and_waits_for_the_export_table():
    async with _client(_google(tables=[])) as http:
        bill = await GoogleBilling("proj", "billing_export", lambda: "token", http).bill(SINCE, UNTIL)
    assert bill.days == {"2026-12-04": {"cost_usd": None, "requests": 9}, "2026-12-05": {"cost_usd": None, "requests": 3}}
    assert any("2 Gemini requests answered with an error" in n for n in bill.notes)
    assert any("has no table" in n for n in bill.notes)


@pytest.mark.asyncio
async def test_google_costs_come_from_the_export_net_of_credits():
    rows = [("2026-12-05", "Gemini 4 Neon Output Tokens", "0.30", "20000", "count", "USD", "1")]
    async with _client(_google(["gcp_billing_export_v1_0000"], rows, first="2026-12-05")) as http:
        bill = await GoogleBilling("proj", "billing_export", lambda: "token", http).bill(SINCE, UNTIL)
    # Before the export's first day there is no figure, not a zero.
    assert bill.days["2026-12-04"]["cost_usd"] is None
    assert bill.days["2026-12-05"]["cost_usd"] == pytest.approx(0.30)
    assert bill.items == [{"item": "Gemini 4 Neon Output Tokens", "cost_usd": 0.30, "quantity": 20000, "unit": "count"}]
    assert "holds cost from 2026-12-05" in bill.notes[-1]
    assert not any("shown in USD" in n for n in bill.notes)


@pytest.mark.asyncio
async def test_google_costs_in_another_currency_are_converted_at_the_exports_rate():
    """The export's cost is in the billing account's currency: read as USD, a
    bill in TWD was 33 times what the calls cost."""
    rows = [("2026-12-04", "Output", "64.0", "1000", "count", "TWD", "32.0"),
            ("2026-12-05", "Output", "33.0", "500", "count", "TWD", "33.0")]
    async with _client(_google(["gcp_billing_export_v1_0000"], rows, first="2026-12-01")) as http:
        bill = await GoogleBilling("proj", "billing_export", lambda: "token", http).bill(SINCE, UNTIL)
    assert [bill.days[d]["cost_usd"] for d in ("2026-12-04", "2026-12-05")] == pytest.approx([2.0, 1.0])
    assert bill.items == [{"item": "Output", "cost_usd": 3.0, "quantity": 1500, "unit": "count"}]
    assert any("Billed in TWD" in n for n in bill.notes)


@pytest.mark.asyncio
async def test_a_google_cost_without_an_exchange_rate_is_an_error():
    rows = [("2026-12-05", "Output", "33.0", "500", "count", "TWD", None)]
    async with _client(_google(["gcp_billing_export_v1_0000"], rows, first="2026-12-01")) as http:
        with pytest.raises(BillingError, match="no exchange rate for TWD"):
            await GoogleBilling("proj", "billing_export", lambda: "token", http).bill(SINCE, UNTIL)


@pytest.mark.asyncio
async def test_every_provider_is_reported_configured_or_not():
    def unreadable(_path):
        raise OSError("no such file")

    async with _client(lambda r: httpx.Response(500)) as http:
        sources = sources_from_env({"XAI_MANAGEMENT_KEY": "m", "OPENAI_ADMIN_KEY": "a",
                                    "GOOGLE_USAGE_CREDENTIALS": "/missing.json"}, http, google_account=unreadable)
        by = {s.family: s for s in sources}
        assert by["xai"] == Unconfigured("xai", "set XAI_API_KEY")
        assert by["openai"] == Unconfigured("openai", "set OPENAI_API_KEY")
        assert isinstance(by["anthropic"], Unconfigured)
        assert "can't be read: no such file" in by["google"].reason

        failing = sources_from_env({"ANTHROPIC_ORG_KEY": "k"}, http)
        bills = {b["family"]: b for b in await gather_bills(failing, SINCE, UNTIL)}
    assert bills["anthropic"]["status"] == "unavailable" and "500" in bills["anthropic"]["reason"]
    assert bills["xai"]["status"] == "not configured"


def test_compare_sets_each_day_billed_against_recorded():
    bills = [
        {"family": "xai", "status": "ok", "scope": "API key k", "notes": [], "items": [],
         "days": {"2026-12-04": {"cost_usd": 1.5, "requests": 3}, "2026-12-05": {"cost_usd": 0.0, "requests": 0}}},
        {"family": "google", "status": "ok", "scope": "Cloud project p", "notes": ["no table"], "items": [],
         "days": {"2026-12-04": {"cost_usd": None, "requests": 2}, "2026-12-05": {"cost_usd": 0.4, "requests": 1}}},
        {"family": "anthropic", "status": "unavailable", "reason": "403"},
    ]
    calls = [
        {"model": "grok-4.7", "day": "2026-12-04", "cost_usd": 1.0},
        {"model": "grok-4.7", "day": "2026-12-04", "cost_usd": None},  # unpriced: counted, no cost
        {"model": "gemini-4-neon", "day": "2026-12-04", "cost_usd": 0.7},
        {"model": "gemini-4-neon", "day": "2026-12-05", "cost_usd": 0.3},
        {"model": "claude-sonnet-5-5", "day": "2026-12-05", "cost_usd": 0.2},
        {"model": "grok-4.7", "day": "2026-12-03", "cost_usd": 9.0},  # before the range
    ]
    rows = {r["family"]: r for r in compare(bills, calls, SINCE, UNTIL)}
    xai = rows["xai"]
    assert xai["days"][0] == {"day": "2026-12-04", "billed_usd": 1.5, "recorded_usd": 1.0, "diff_usd": 0.5,
                              "billed_requests": 3, "recorded_calls": 2}
    assert xai["total"]["diff_usd"] == pytest.approx(0.5)
    # A day the provider gave no cost for is left out of the difference.
    google = rows["google"]["total"]
    assert google["billed_usd"] == pytest.approx(0.4) and google["recorded_usd"] == pytest.approx(1.0)
    assert google["diff_usd"] == pytest.approx(0.1)
    assert rows["anthropic"]["status"] == "unavailable" and rows["anthropic"]["days"][1]["billed_usd"] is None
    assert rows["anthropic"]["total"]["recorded_usd"] == pytest.approx(0.2)
    assert rows["openai"]["status"] == "not configured"


def test_billing_imports_nothing_from_the_app():
    import pathlib
    import re

    package = pathlib.Path(__file__).parent.parent / "app" / "billing"
    for source in package.glob("*.py"):
        imports = re.findall(r"^\s*(?:from|import) (app\.[\w.]+)", source.read_text(), re.M)
        assert all(i.startswith("app.billing") for i in imports), (source.name, imports)
