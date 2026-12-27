"""OpenAI answers written on the person's own ChatGPT plan.

OpenAI lets an open-source app that runs locally use the ChatGPT plan of the
person who signed in ("ChatGPT plan usage",
https://developers.openai.com/siwc/token-sharing-open-source): the same public
Responses API, with an access token of theirs in place of an API key. What it
writes counts toward the plan's allowance and costs nothing more.

- ``PlanAccount`` is the sign-in kept on disk (``Storage.plan_path``): its
  tokens, the models the plan offers, whether answers use it (``on``: signing
  in alone changes nothing) and why it can't be used right now.
- ``PlanFirst`` stands where ChatOpenAI keeps the SDK's client: a streamed
  answer is asked on the plan first, and at the API key when the plan doesn't
  give one. That is only decided before any text has arrived, and the reply
  says so (``plan_refusal``), since the API key is billed.

What the plan's route doesn't take: ``system`` items (developer ones are the
same thing there), a stored answer (so one whose connection dies can't be
fetched, unlike llm/recovery.py's), and bodies over about 1 MiB. Signing in is
llm/chatgpt_login.py."""

import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Mapping, Optional

import httpx

from app.core.storage import current_storage, has_storage

log = logging.getLogger(__name__)

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
USAGE_PAGE = "https://chatgpt.com/settings/usage"

REFRESH_BEFORE = 300.0  # seconds before the access token (an hour long) expires
PAUSE_AFTER_LIMIT = 1800.0  # the limit's error doesn't say when it resets
# Without compression the route refuses bodies over about 1 MiB (seen by
# other clients; the docs don't mention it).
LARGEST_BODY = 1_000_000

PAID_BY = "crucible_paid_by"
PLAN = "chatgpt_plan"
REFUSED = "crucible_plan_refused"

# The refresh token can't be used again: only signing in helps.
_ENDED = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
          "refresh_token_invalidated", "refresh_token_reused"}


class PlanUnavailable(Exception):
    """The plan can't write this answer; the message says why, to a person."""


def _error_code(response: httpx.Response) -> str:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return ""
    return str((error.get("code") or error.get("type") or "") if isinstance(error, dict) else error or "")


class PlanAccount:
    """The sign-in stored at ``path``. Several processes share it (the web
    server, the CLI, an MCP server per agent session), and OpenAI ends a
    sign-in whose refresh token is used twice: so tokens are renewed under a
    lock on the file, by whichever process comes first, and every use reads
    the file again."""

    def __init__(self, path: str, issuer: str = ISSUER, api: str = RESOURCE, clock: Callable[[], float] = time.time):
        self.path = path
        self.issuer, self.api = issuer, api
        self._clock = clock

    def oauth(self, action: str, **form: str) -> httpx.Response:
        """POST to OpenAI's ``token`` or ``revoke`` endpoint."""
        return httpx.post(f"{self.issuer}/api/accounts/oauth/{action}", timeout=30, data=form)

    def read(self) -> dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    @contextmanager
    def change(self) -> Iterator[dict[str, Any]]:
        """The stored record, to change in place: written back whole (mode
        600, replaced in one step) while no other process can. Also when the
        block raises, so tokens that were just renewed are never lost."""
        import fcntl  # not on Windows, where the app runs without a plan

        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        with open(os.open(self.path + ".lock", os.O_CREAT | os.O_RDWR, 0o600), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            record = self.read()
            before = json.dumps(record, sort_keys=True)
            try:
                yield record
            finally:
                if json.dumps(record, sort_keys=True) != before:
                    fd, name = tempfile.mkstemp(dir=folder, prefix=".chatgpt-plan-")  # mkstemp's mode is 600
                    with open(fd, "w", encoding="utf-8") as f:
                        json.dump(record, f, indent=1)
                    os.replace(name, self.path)

    @property
    def in_use(self) -> bool:
        record = self.read()
        return bool(record.get("on") and record.get("refresh_token"))

    def turn(self, on: bool) -> None:
        """Let answers use the plan, or not."""
        with self.change() as record:
            if on and not record.get("refresh_token"):
                raise PlanUnavailable("nobody is signed in to ChatGPT")
            record["on"] = on

    def status(self) -> dict[str, Any]:
        """{state: signed out | ended | off | paused | in use, models (None: unknown)}."""
        record = self.read()
        state = ("signed out" if not record.get("refresh_token") else "ended" if record.get("ended")
                 else "off" if not record.get("on")
                 else "paused" if record.get("paused_until", 0) > self._clock() else "in use")
        return {"state": state, "models": record.get("models")}

    def offers(self, model_id: str) -> bool:
        """Whether to ask the plan for this model: also when its models
        couldn't be read, since the plan's own refusal is then reported."""
        models = self.read().get("models")
        return models is None or model_id in models

    def token(self) -> str:
        """An access token good for a while yet; PlanUnavailable when the plan
        shouldn't or can't be asked."""
        record = self.read()
        self._usable(record)
        if record["expires_at"] - self._clock() > REFRESH_BEFORE:
            return record["access_token"]
        with self.change() as record:
            self._usable(record)
            # Another process may have renewed it while this one waited.
            if renew := record["expires_at"] - self._clock() <= REFRESH_BEFORE:
                self._renew(record)
        if renew:
            self.read_models(record["access_token"])
        return record["access_token"]

    def _usable(self, record: Mapping[str, Any]) -> None:
        if record.get("ended"):
            raise PlanUnavailable("the ChatGPT sign-in has ended (crucible chatgpt login)")
        if not record.get("refresh_token"):
            raise PlanUnavailable("nobody is signed in to ChatGPT")
        if record.get("paused_until", 0) > self._clock():
            raise PlanUnavailable("the ChatGPT plan's usage limit was reached")

    def _renew(self, record: dict[str, Any]) -> None:
        try:
            response = self.oauth("token", grant_type="refresh_token", client_id=record["client_id"],
                                  refresh_token=record["refresh_token"], resource=RESOURCE)
        except httpx.HTTPError as error:
            raise PlanUnavailable(f"the ChatGPT sign-in couldn't be renewed ({type(error).__name__})") from None
        if response.status_code != 200:
            code = _error_code(response)
            if code in _ENDED:
                record["ended"] = code
                log.error("The ChatGPT sign-in has ended (%s): OpenAI answers are billed to the API key until "
                          "someone runs `crucible chatgpt login`.", code)
                self._usable(record)
            raise PlanUnavailable(f"the ChatGPT sign-in couldn't be renewed (HTTP {response.status_code} {code})".rstrip())
        self.keep(record, response.json())

    def keep(self, record: dict[str, Any], tokens: Mapping[str, Any]) -> None:
        """Put a token response into the record."""
        record.update(access_token=tokens["access_token"], refresh_token=tokens["refresh_token"],
                      expires_at=self._clock() + float(tokens.get("expires_in") or 3600))
        if tokens.get("scope"):
            record["scopes"] = tokens["scope"].split()
        for gone in ("ended", "paused_until"):
            record.pop(gone, None)

    def read_models(self, access_token: str) -> None:
        """Ask what the plan offers and store it. A failure keeps the last list."""
        try:
            response = httpx.get(f"{self.api}/models", timeout=30, headers={"Authorization": f"Bearer {access_token}"})
            response.raise_for_status()
            models = [m["slug"] for m in response.json()["models"] if m.get("visibility") == "list"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            log.warning("Could not read the ChatGPT plan's models: %s", type(error).__name__)
            return
        with self.change() as record:
            record["models"] = models

    def pause(self) -> None:
        with self.change() as record:
            record["paused_until"] = self._clock() + PAUSE_AFTER_LIMIT

    def sign_out(self) -> bool:
        """Forget the tokens, keeping the registration for a later sign-in.
        Whether OpenAI confirmed that the session ended."""
        with self.change() as record:
            confirmed = True
            if record.get("refresh_token"):
                try:
                    confirmed = self.oauth("revoke", token=record["refresh_token"], token_type_hint="refresh_token",
                                           client_id=record["client_id"]).status_code == 200
                except httpx.HTTPError:
                    confirmed = False
            for name in set(record) - {"client_id", "host_id", "subject", "email"}:
                del record[name]
        return confirmed


def current_plan() -> Optional[PlanAccount]:
    """The sign-in this run's storage holds; None unless it is there and on."""
    if not has_storage():
        return None
    account = PlanAccount(current_storage().plan_path)
    return account if account.in_use else None


def plan_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The request as the plan's route takes it."""
    items = [{**item, "role": "developer"} if isinstance(item, dict) and item.get("role") == "system" else item
             for item in payload["input"]]
    return {**payload, "input": items, "store": False, "stream": True}


def paid_by_plan(message: Any) -> bool:
    return _note(message).get(PAID_BY) == PLAN


def plan_refusal(message: Any) -> Optional[str]:
    """Why a reply was billed to the API key though a plan is signed in."""
    return _note(message).get(REFUSED)


def _note(message: Any) -> Mapping[str, Any]:
    # LangChain keeps a response's own `metadata` on the message.
    note = (getattr(message, "response_metadata", None) or {}).get("metadata")
    return note if isinstance(note, dict) else {}


class PlanFirst:
    """An OpenAI client whose streamed Responses calls are asked on
    ``account``'s plan first, then of ``client``. Everything else is
    ``client``'s."""

    def __init__(self, client: Any, account: PlanAccount):
        self._wrapped = client
        self.responses = _Responses(client, account)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


class _Responses:
    def __init__(self, client: Any, account: PlanAccount):
        self._client, self._account = client, account

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client.responses, name)

    def create(self, **payload: Any) -> Any:
        if payload.get("stream") and self._account.offers(payload["model"]):
            return _Stream(self._client, self._account, payload)
        return self._client.responses.create(**payload)


class _Stream:
    def __init__(self, client: Any, account: PlanAccount, payload: Mapping[str, Any]):
        self._client, self._account, self._payload = client, account, payload
        self._events = self._read()

    def __enter__(self) -> "_Stream":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._events.close()

    def __iter__(self) -> Iterator[Any]:
        return self._events

    def _read(self) -> Iterator[Any]:
        try:
            yield from self._on_plan()
            return
        except PlanUnavailable as reason:
            refused = str(reason)
        log.warning("%s was asked at the API key: %s", self._payload["model"], refused)
        with self._client.responses.create(**self._payload) as stream:
            for event in stream:
                yield _noted(event, {REFUSED: refused})

    def _on_plan(self) -> Iterator[Any]:
        """The plan's answer. PlanUnavailable only before any of it was
        passed on: until its first text everything is held back."""
        import openai

        payload = plan_payload(self._payload)
        if len(json.dumps(payload, ensure_ascii=False, default=str).encode()) > LARGEST_BODY:
            raise PlanUnavailable("the request is larger than the ChatGPT plan takes")
        # The token goes to OpenAI itself, wherever the API key's client is pointed.
        client = self._client.with_options(api_key=self._account.token(), base_url=self._account.api, max_retries=0)
        held: Optional[list[Any]] = []
        try:
            with client.responses.create(**payload) as stream:
                for event in stream:
                    if held is not None:
                        if event.type in ("error", "response.failed"):
                            error = event if event.type == "error" else event.response.error
                            raise self._refused(getattr(error, "code", None), getattr(error, "message", None))
                        held.append(event)
                        if not event.type.startswith(("response.output_text.", "response.refusal.")) and event.type not in (
                                "response.completed", "response.incomplete"):
                            continue
                        ready, held = held, None
                    else:
                        ready = [event]
                    for e in ready:
                        yield _noted(e, {PAID_BY: PLAN})
        except openai.APIStatusError as error:
            if held is None:
                raise
            raise self._refused(error.code or f"HTTP {error.status_code}", error.message) from None
        except openai.APIConnectionError as error:
            if held is None:
                raise
            raise PlanUnavailable(f"the connection was lost before it answered ({type(error).__name__})") from None
        if held is not None:
            raise PlanUnavailable("the connection closed before it answered")

    def _refused(self, code: Optional[str], message: Optional[str]) -> PlanUnavailable:
        if "usage_limit_exceeded" in (code or ""):
            self._account.pause()
            return PlanUnavailable("the ChatGPT plan's usage limit was reached")
        # The message may name the account, and the reason is stored with the
        # reply: only the log gets it.
        log.warning("The ChatGPT plan refused %s: %s %s", self._payload["model"], code, message)
        return PlanUnavailable(f"the ChatGPT plan refused it ({code or 'no code given'})")


def _noted(event: Any, note: Mapping[str, str]) -> Any:
    if event.type in ("response.completed", "response.incomplete"):
        event.response.metadata = {**(event.response.metadata or {}), **note}
    return event
