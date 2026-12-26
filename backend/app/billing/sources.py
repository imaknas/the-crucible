"""One BillingSource per provider: what its own usage and cost API says this
app was billed, per UTC day.

Each source reads with credentials that can only read usage (an xAI
management key with billing read, an OpenAI admin key made read-only, an
Anthropic admin key, a Google service account with Monitoring and BigQuery
read) and covers this app's usage only where the provider can tell it
apart: xAI by the app's API key, OpenAI by the project that key belongs to.
Anthropic's report covers the whole organization, Google's the Cloud
project. A source that can't answer raises BillingError with the
provider's reason; nothing falls back to another account or guesses.
"""

import asyncio
import datetime as dt
import os
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Set, Tuple, Union

import httpx


class BillingError(RuntimeError):
    """A provider's usage API refused or failed; the message says why."""


@dataclass
class Bill:
    """What a provider billed over a range of UTC days.

    ``days``: day -> {"cost_usd": float or None (no cost data), "requests":
    int or None (not reported)}; ``items``: the provider's own line items
    summed over the range, most expensive first ({item, cost_usd, quantity,
    unit}); ``scope``: what the figures cover; ``notes``: anything that
    limits them."""

    family: str
    scope: str
    days: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    items: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


class BillingSource(Protocol):
    family: str

    async def bill(self, since: dt.date, until: dt.date) -> Bill:
        """What the provider billed from ``since`` up to, not including, ``until`` (UTC days)."""
        ...


@dataclass(frozen=True)
class Unconfigured:
    """A provider whose usage can't be read here, and what to set so it can."""

    family: str
    reason: str


def _days(since: dt.date, until: dt.date) -> List[str]:
    return [(since + dt.timedelta(days=i)).isoformat() for i in range((until - since).days)]


def _empty_days(since: dt.date, until: dt.date, requests: bool = True) -> Dict[str, Dict[str, Any]]:
    return {d: {"cost_usd": 0.0, "requests": 0 if requests else None} for d in _days(since, until)}


def _items(totals: Mapping[str, List[float]], units: Optional[Mapping[str, str]] = None) -> List[Dict[str, Any]]:
    rows = [{"item": k, "cost_usd": v[0], "quantity": v[1], "unit": (units or {}).get(k)} for k, v in totals.items()]
    return sorted(rows, key=lambda r: -r["cost_usd"])


async def _json(response: httpx.Response, provider: str) -> Any:
    if response.status_code >= 400:
        try:
            body = response.json()
        except ValueError:
            body = response.text[:300]
        message = body
        if isinstance(body, dict):
            error = body.get("error")
            message = (error.get("message") if isinstance(error, dict) else error) or body.get("message") or body
        raise BillingError(f"{provider} answered {response.status_code}: {message}")
    return response.json()


class XAIBilling:
    """xAI's usage API (management-api.x.ai), for the app's own API key: the
    team and key are read from the key itself (api.x.ai/v1/api-key)."""

    family = "xai"
    API = "https://api.x.ai"
    MANAGEMENT = "https://management-api.x.ai"

    def __init__(self, management_key: str, api_key: str, http: httpx.AsyncClient):
        self.management_key, self.api_key, self.http = management_key, api_key, http

    async def bill(self, since: dt.date, until: dt.date) -> Bill:
        me = await _json(await self.http.get(f"{self.API}/v1/api-key",
                                             headers={"Authorization": f"Bearer {self.api_key}"}), "xAI")
        team, key_id = me["team_id"], me["api_key_id"]
        request = {"analyticsRequest": {
            "timeRange": {"startTime": f"{since} 00:00:00", "endTime": f"{until} 00:00:00", "timezone": "Etc/GMT"},
            "timeUnit": "TIME_UNIT_DAY",
            "values": [{"name": n, "aggregation": "AGGREGATION_SUM"} for n in ("usd", "units", "transactions")],
            "groupBy": ["description", "unit_type"],
            "filters": [f"api_key_id:{key_id}"],
        }}
        data = await _json(await self.http.post(f"{self.MANAGEMENT}/v1/billing/teams/{team}/usage", json=request,
                                                headers={"Authorization": f"Bearer {self.management_key}"}), "xAI")
        bill = Bill(self.family, f"API key {key_id}", _empty_days(since, until))
        # A request is counted once per unit type it was billed for: its
        # requests that day are the most any unit type of that model counted.
        requests: Dict[Tuple[str, str], float] = defaultdict(float)
        totals: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0.0])
        units: Dict[str, str] = {}
        for series in data.get("timeSeries") or []:
            description, unit_type = (series.get("group") or ["?", "?"])[:2]
            model = description.removeprefix("API ")
            item = f"{model}, {unit_type}"
            units[item] = "searches" if "search" in unit_type.lower() else "tokens"
            for point in series.get("dataPoints") or []:
                day = point["timestamp"][:10]
                usd, quantity, count = (list(point.get("values") or []) + [0, 0, 0])[:3]
                if day in bill.days:
                    bill.days[day]["cost_usd"] += usd
                    requests[(day, model)] = max(requests[(day, model)], count)
                totals[item][0] += usd
                totals[item][1] += quantity
        for (day, _model), count in requests.items():
            bill.days[day]["requests"] += int(count)
        bill.items = _items(totals, units)
        if data.get("limitReached"):
            bill.notes.append("xAI hit its row limit: the figures may be incomplete; ask for fewer days.")
        return bill


class OpenAIBilling:
    """OpenAI's organization Costs and Usage APIs, for the project the app's
    API key belongs to (found by matching the key's redacted form)."""

    family = "openai"
    API = "https://api.openai.com/v1/organization"

    def __init__(self, admin_key: str, api_key: str, http: httpx.AsyncClient):
        self.admin_key, self.api_key, self.http = admin_key, api_key, http

    async def _get(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        return await _json(await self.http.get(f"{self.API}{path}", params=params,
                                               headers={"Authorization": f"Bearer {self.admin_key}"}), "OpenAI")

    async def _listed(self, path: str) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        after: Optional[str] = None
        while True:
            page = await self._get(path, {"limit": 100, **({"after": after} if after else {})})
            rows.extend(page.get("data") or [])
            if not page.get("has_more") or not page.get("data"):
                return rows
            after = page.get("last_id") or page["data"][-1]["id"]

    def _is_ours(self, redacted: str) -> bool:
        head, _, rest = redacted.partition("*")
        tail = rest.rsplit("*", 1)[-1]
        return bool(head) and len(head) + len(tail) >= 8 and self.api_key.startswith(head) and self.api_key.endswith(tail)

    async def project(self) -> Tuple[str, str]:
        """The (id, name) of the project the app's API key belongs to."""
        for project in await self._listed("/projects"):
            for key in await self._listed(f"/projects/{project['id']}/api_keys"):
                if self._is_ours(key.get("redacted_value") or ""):
                    return project["id"], project.get("name") or project["id"]
        raise BillingError("OpenAI: no project of this organization holds the app's OPENAI_API_KEY.")

    async def _buckets(self, path: str, params: Mapping[str, Any]) -> List[Dict[str, Any]]:
        buckets: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            page = await self._get(path, {**params, **({"page": page_token} if page_token else {})})
            buckets.extend(page.get("data") or [])
            page_token = page.get("next_page")
            if not page.get("has_more") or not page_token:
                return buckets

    async def bill(self, since: dt.date, until: dt.date) -> Bill:
        project_id, name = await self.project()
        span = {"start_time": _epoch(since), "end_time": _epoch(until), "bucket_width": "1d",
                "limit": 31, "project_ids": project_id}
        bill = Bill(self.family, f"project {name}", _empty_days(since, until))
        totals: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0.0])
        for bucket in await self._buckets("/costs", {**span, "group_by": "line_item"}):
            day = _day(bucket["start_time"])
            for row in bucket.get("results") or []:
                usd = float((row.get("amount") or {}).get("value") or 0)
                item = row.get("line_item") or "other"
                if day in bill.days:
                    bill.days[day]["cost_usd"] += usd
                totals[item][0] += usd
                totals[item][1] += float(row.get("quantity") or 0)
        for bucket in await self._buckets("/usage/completions", {**span, "group_by": "model"}):
            day = _day(bucket["start_time"])
            if day in bill.days:
                bill.days[day]["requests"] += sum(int(r.get("num_model_requests") or 0) for r in bucket.get("results") or [])
        bill.items = _items(totals)
        return bill


class AnthropicBilling:
    """Anthropic's Usage & Cost Admin API: the organization's cost report.
    It needs an Admin key (sk-ant-admin…), which only organizations, not
    individual accounts, can make; it reports no request counts."""

    family = "anthropic"
    API = "https://api.anthropic.com/v1/organizations"

    def __init__(self, admin_key: str, http: httpx.AsyncClient):
        self.admin_key, self.http = admin_key, http

    async def bill(self, since: dt.date, until: dt.date) -> Bill:
        bill = Bill(self.family, "the whole organization", _empty_days(since, until, requests=False))
        totals: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0.0])
        params: Dict[str, Any] = {"starting_at": f"{since}T00:00:00Z", "ending_at": f"{until}T00:00:00Z",
                                  "group_by[]": "description", "limit": 31}
        headers = {"x-api-key": self.admin_key, "anthropic-version": "2023-06-01"}
        while True:
            page = await _json(await self.http.get(f"{self.API}/cost_report", params=params, headers=headers),
                               "Anthropic")
            for bucket in page.get("data") or []:
                day = bucket["starting_at"][:10]
                for row in bucket.get("results") or []:
                    usd = float(row.get("amount") or 0) / 100  # cents, as a decimal string
                    if day in bill.days:
                        bill.days[day]["cost_usd"] += usd
                    totals[row.get("description") or row.get("model") or "other"][0] += usd
            if not page.get("has_more") or not page.get("next_page"):
                break
            params["page"] = page["next_page"]
        bill.items = _items(totals)
        return bill


GEMINI_SERVICE = "generativelanguage.googleapis.com"
# The calls that answer (GetModel, ListModels and the like are free): Google's
# names for generateContent and for the Interactions API's create.
GENERATING = ("GenerateContent", "StreamGenerateContent", "CreateInteractionHttp")


class GoogleBilling:
    """Google Cloud: requests from Cloud Monitoring (every API's request
    count, kept about six weeks), cost from the Cloud Billing export to
    BigQuery, which holds data only once the export is turned on.
    ``token`` returns an OAuth access token for the service account."""

    family = "google"
    MONITORING = "https://monitoring.googleapis.com/v3"
    BIGQUERY = "https://bigquery.googleapis.com/bigquery/v2"

    def __init__(self, project: str, dataset: str, token: Callable[[], str], http: httpx.AsyncClient):
        self.project, self.dataset, self.token, self.http = project, dataset, token, http

    async def bill(self, since: dt.date, until: dt.date) -> Bill:
        headers = {"Authorization": f"Bearer {await asyncio.to_thread(self.token)}"}
        bill = Bill(self.family, f"Cloud project {self.project}", _empty_days(since, until))
        errors = await self._requests(bill, since, until, headers)
        if errors:
            bill.notes.append(f"{errors} Gemini requests answered with an error (4xx/5xx); they aren't counted.")
        await self._costs(bill, since, until, headers)
        return bill

    async def _requests(self, bill: Bill, since: dt.date, until: dt.date, headers: Mapping[str, str]) -> int:
        params: Dict[str, Any] = {
            "filter": f'metric.type="serviceruntime.googleapis.com/api/request_count" '
                      f'AND resource.labels.service="{GEMINI_SERVICE}"',
            "interval.startTime": f"{since}T00:00:00Z", "interval.endTime": f"{until}T00:00:00Z",
            # Periods end at the interval's end, so each is one UTC day.
            "aggregation.alignmentPeriod": "86400s", "aggregation.perSeriesAligner": "ALIGN_SUM",
            "aggregation.crossSeriesReducer": "REDUCE_SUM",
            "aggregation.groupByFields": ["resource.labels.method", "metric.labels.response_code_class"],
        }
        errors = 0
        while True:
            page = await _json(await self.http.get(f"{self.MONITORING}/projects/{self.project}/timeSeries",
                                                   params=params, headers=headers), "Google Cloud Monitoring")
            for series in page.get("timeSeries") or []:
                method = (series.get("resource", {}).get("labels") or {}).get("method", "")
                if not method.endswith(GENERATING):
                    continue
                ok = (series.get("metric", {}).get("labels") or {}).get("response_code_class") == "2xx"
                for point in series.get("points") or []:
                    end = dt.datetime.fromisoformat(point["interval"]["endTime"].replace("Z", "+00:00"))
                    day = (end - dt.timedelta(seconds=1)).date().isoformat()
                    count = int(point.get("value", {}).get("int64Value") or 0)
                    if not ok:
                        errors += count
                    elif day in bill.days:
                        bill.days[day]["requests"] += count
            if not page.get("nextPageToken"):
                return errors
            params["pageToken"] = page["nextPageToken"]

    async def _costs(self, bill: Bill, since: dt.date, until: dt.date, headers: Mapping[str, str]) -> None:
        tables = await _json(await self.http.get(
            f"{self.BIGQUERY}/projects/{self.project}/datasets/{self.dataset}/tables", headers=headers), "BigQuery")
        names = [t["tableReference"]["tableId"] for t in tables.get("tables") or []
                 if t["tableReference"]["tableId"].startswith("gcp_billing_export_v1_")]
        if not names:
            for day in bill.days.values():
                day["cost_usd"] = None
            bill.notes.append(f"No cost yet: the billing export in BigQuery dataset {self.dataset} has no table. "
                              "Google creates it a few hours after the export is turned on.")
            return
        table = f"`{self.project}.{self.dataset}.{names[0]}`"
        # Net of credits (the free search allowance comes back as one), in the
        # billing account's currency; each row carries its rate from USD.
        sql = f"""
            SELECT FORMAT_DATE('%F', DATE(usage_start_time)) AS day, sku.description AS item,
                   SUM(cost) + SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c), 0)) AS amount,
                   SUM(usage.amount) AS quantity, ANY_VALUE(usage.unit) AS unit,
                   currency, currency_conversion_rate AS rate
            FROM {table}
            WHERE project.id = @project AND usage_start_time >= @since AND usage_start_time < @until
              AND (service.description LIKE '%Gemini%' OR service.description LIKE '%Generative Language%')
            GROUP BY day, item, currency, rate"""
        rows = await self._query(sql, {"project": ("STRING", self.project), "since": ("TIMESTAMP", f"{since} 00:00:00"),
                                       "until": ("TIMESTAMP", f"{until} 00:00:00")}, headers)
        first = await self._query(f"SELECT FORMAT_DATE('%F', DATE(MIN(usage_start_time))) FROM {table}", {}, headers)
        totals: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0.0])
        units: Dict[str, str] = {}
        converted: Set[str] = set()
        for day, item, amount, quantity, unit, currency, rate in rows:
            if not float(rate or 0):
                raise BillingError(f"BigQuery: the billing export gives no exchange rate for {currency} on {day}.")
            usd = float(amount or 0) / float(rate)
            if currency != "USD":
                converted.add(currency)
            if day in bill.days:
                bill.days[day]["cost_usd"] += usd
            totals[item][0] += usd
            totals[item][1] += float(quantity or 0)
            units[item] = unit
        bill.items = _items(totals, units)
        if converted:
            bill.notes.append(f"Billed in {', '.join(sorted(converted))}, shown in USD at the rate Google billed each day.")
        start = first[0][0] if first and first[0] else None
        if start and start > since.isoformat():
            for day, values in bill.days.items():
                if day < start:
                    values["cost_usd"] = None
            bill.notes.append(f"The billing export holds cost from {start} on.")

    async def _query(self, sql: str, params: Mapping[str, Tuple[str, str]], headers: Mapping[str, str]) -> List[list]:
        body = {"query": sql, "useLegacySql": False, "timeoutMs": 60000,
                "parameterMode": "NAMED",
                "queryParameters": [{"name": k, "parameterType": {"type": t}, "parameterValue": {"value": v}}
                                    for k, (t, v) in params.items()]}
        data = await _json(await self.http.post(f"{self.BIGQUERY}/projects/{self.project}/queries", json=body,
                                                headers=headers), "BigQuery")
        if not data.get("jobComplete", True):
            raise BillingError("BigQuery: the cost query didn't finish within a minute; try again.")
        return [[cell.get("v") for cell in row.get("f") or []] for row in data.get("rows") or []]


def _epoch(day: dt.date) -> int:
    return int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp())


def _day(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).date().isoformat()


def service_account(path: str) -> Tuple[str, Callable[[], str]]:
    """The Cloud project of a service account key file, and a function that
    returns a fresh access token for it (blocking: it may call Google)."""
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account as sa

    credentials = sa.Credentials.from_service_account_file(
        os.path.expanduser(path), scopes=["https://www.googleapis.com/auth/cloud-platform"])

    def token() -> str:
        if not credentials.valid:
            credentials.refresh(Request())
        return credentials.token

    return credentials.project_id, token


def sources_from_env(env: Mapping[str, str], http: httpx.AsyncClient,
                     google_account: Callable[[str], Tuple[str, Callable[[], str]]] = service_account,
                     ) -> List[Union[BillingSource, Unconfigured]]:
    """A source for each provider whose usage credentials are set, or what to
    set for those that aren't."""
    def missing(*names: str) -> List[str]:
        return [n for n in names if not env.get(n)]

    out: List[Union[BillingSource, Unconfigured]] = []
    if lacking := missing("XAI_MANAGEMENT_KEY", "XAI_API_KEY"):
        out.append(Unconfigured("xai", f"set {' and '.join(lacking)}"))
    else:
        out.append(XAIBilling(env["XAI_MANAGEMENT_KEY"], env["XAI_API_KEY"], http))
    if lacking := missing("OPENAI_ADMIN_KEY", "OPENAI_API_KEY"):
        out.append(Unconfigured("openai", f"set {' and '.join(lacking)}"))
    else:
        out.append(OpenAIBilling(env["OPENAI_ADMIN_KEY"], env["OPENAI_API_KEY"], http))
    if missing("ANTHROPIC_ORG_KEY"):
        out.append(Unconfigured("anthropic", "set ANTHROPIC_ORG_KEY (an Admin API key)"))
    else:
        out.append(AnthropicBilling(env["ANTHROPIC_ORG_KEY"], http))
    if missing("GOOGLE_USAGE_CREDENTIALS"):
        out.append(Unconfigured("google", "set GOOGLE_USAGE_CREDENTIALS (a service account key file)"))
    else:
        try:
            project, token = google_account(env["GOOGLE_USAGE_CREDENTIALS"])
        except (OSError, ValueError) as e:
            out.append(Unconfigured("google", f"GOOGLE_USAGE_CREDENTIALS can't be read: {e}"))
        else:
            out.append(GoogleBilling(project, env.get("GOOGLE_BILLING_DATASET") or "billing_export", token, http))
    return out
