"""OpenAI answers on the person's ChatGPT plan (llm/chatgpt_plan.py) and the
sign-in for it (llm/chatgpt_login.py), against a local server that plays
OpenAI: its token endpoint, model list and Responses API. What the plan is
sent must follow the route's documented rules; whatever it can't write is
asked at the API key, and the reply says so."""

import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from typer.testing import CliRunner

from app.cli import app as cli_app
from app.core.storage import current_storage
from app.llm import chatgpt_login
from app.llm.chatgpt_login import SignIn, SignInFailed
from app.llm.chatgpt_plan import LARGEST_BODY, PLAN_SCOPE, PlanAccount, current_plan
from app.llm.plans import CHATGPT_PLAN, paid_by_plan, plan_refusal
from app.llm.providers import CallTimeout, OpenAIProvider
from app.services import reconcile, spend
from app.services.metrics import describe, message_metrics
from tests.test_reply_recovery import EVENTS, TEXT

MODEL = "gpt-5.4"
# Fields the route refuses (its "preview limitations" page).
REFUSED_FIELDS = {"background", "conversation", "max_output_tokens", "max_tool_calls", "metadata", "moderation",
                  "multi_agent", "prompt", "prompt_cache_retention", "safety_identifier", "temperature", "top_logprobs",
                  "top_p", "truncation", "user", "previous_response_id"}


class OpenAI:
    """What the server saw, and how it behaves."""

    def __init__(self):
        self.responses: list[tuple[str, dict]] = []  # (paid by, body)
        self.forms: list[dict] = []
        self.refresh_token = "refresh-0"
        self.renewals = 0
        self.renewal_error = None  # (status, body)
        self.refuses = None  # the plan's answer: (status, body)
        self.plan_events = EVENTS
        self.models = [{"slug": MODEL, "visibility": "list"}, {"slug": "internal", "visibility": "hide"}]
        self.scope = f"openid offline_access {PLAN_SCOPE}"
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self._json(*((500, {}) if fake.models is None else (200, {"models": fake.models})))

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/v1/responses":
                    payer = "api key" if self.headers["Authorization"] == "Bearer sk-api" else "plan"
                    fake.responses.append((payer, json.loads(body)))
                    if payer == "plan" and fake.refuses:
                        self._json(*fake.refuses)
                        return
                    self._stream(fake.plan_events if payer == "plan" else EVENTS)
                    return
                form = dict(parse_qsl(body.decode()))
                fake.forms.append({"path": self.path, **form})
                self._json(*fake.token(form) if self.path.endswith("/token") else (200, {}))

            def do_DELETE(self):  # the stored copy of an answer the API key wrote
                self._json(200, {})

            def _stream(self, events):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for event in events:
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

            def _json(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *_args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def token(self, form):
        if form["grant_type"] == "refresh_token":
            time.sleep(0.1)  # long enough for a second process to come along
            if self.renewal_error:
                return self.renewal_error
            if form["refresh_token"] != self.refresh_token:
                return 400, {"error": {"code": "refresh_token_reused", "message": "used"}}
        self.renewals += 1
        self.refresh_token = f"refresh-{self.renewals}"
        return 200, {"access_token": f"access-{self.renewals}", "refresh_token": self.refresh_token,
                     "id_token": "id", "expires_in": 3600, "scope": self.scope}

    def payers(self):
        return [payer for payer, _ in self.responses]


@pytest.fixture
def openai(monkeypatch):
    fake = OpenAI()
    monkeypatch.setenv("OPENAI_BASE_URL", f"{fake.url}/v1")
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def account(openai):
    return _account(openai)


def _account(openai, **record):
    account = PlanAccount(current_storage().plan_path, issuer=openai.url, api=f"{openai.url}/v1")
    with account.change() as stored:
        stored.update({"client_id": "oaiapp_1", "host_id": "urn:uuid:h", "subject": "person", "access_token": "access-0",
                       "refresh_token": "refresh-0", "expires_at": time.time() + 3600, "models": [MODEL], "on": True, **record})
    return account


def _model(account, **kwargs):
    return OpenAIProvider(CallTimeout(read=5, connect=5), plan=lambda: account).create(MODEL, "sk-api", **kwargs)


def _ask(account):
    return _model(account).invoke([HumanMessage("Why?")], stream=True)


def _streamed(model, messages):
    whole = None
    for chunk in model.stream(messages):
        whole = chunk if whole is None else whole + chunk
    return whole


# ── What the plan is asked, and what its answer is ───────────────────


def test_a_streamed_answer_is_written_on_the_plan(openai, account):
    reply = _streamed(_model(account), [HumanMessage("Why?")])
    assert openai.payers() == ["plan"]
    assert reply.text == TEXT
    assert paid_by_plan(reply) and plan_refusal(reply) is None
    assert reply.usage_metadata["input_tokens"] == 1200


def test_the_request_follows_the_plans_rules(openai, account):
    provider = OpenAIProvider(plan=lambda: account)
    model = provider.with_web_search(provider.create(MODEL, "sk-api", effort="high"))
    _streamed(model, [SystemMessage("The attached documents."), HumanMessage("Q1"), AIMessage("A1"), HumanMessage("Q2")])
    [(_, body)] = openai.responses
    assert body["store"] is False and body["stream"] is True
    assert not REFUSED_FIELDS & set(body)
    assert [item["role"] for item in body["input"]] == ["developer", "user", "assistant", "user"]
    assert body["reasoning"]["effort"] == "high" and body["tools"]


def test_web_search_is_asked_for_by_the_name_the_plan_knows(openai, account):
    provider = OpenAIProvider(plan=lambda: account)
    _streamed(provider.with_web_search(_model(account)), "New?")
    openai.refuses = (429, {"error": {"type": "usage_limit_reached"}})
    _streamed(provider.with_web_search(_model(account)), "New?")
    assert [(payer, body["tools"][0]["type"]) for payer, body in openai.responses] == [
        ("plan", "web_search"), ("plan", "web_search"), ("api key", "web_search_preview")]


def test_a_helper_call_which_does_not_stream_uses_the_api_key(openai, account):
    model = _model(account)
    assert not model._use_responses_api({"model": MODEL})
    with pytest.raises(Exception):  # the fake has no chat/completions
        model.invoke([HumanMessage("Summarize.")])
    assert openai.responses == []


def test_a_model_the_plan_does_not_offer_uses_the_api_key(openai):
    reply = _streamed(_model(_account(openai, models=["another"])), [HumanMessage("Why?")])
    assert openai.payers() == ["api key"]
    assert not paid_by_plan(reply) and plan_refusal(reply) is None


def test_only_a_sign_in_that_was_turned_on_is_used(openai):
    assert current_plan() is None
    account = _signed_out(openai)
    _sign_in(account, client_id="c")
    assert current_plan() is None and account.status()["state"] == "off"
    assert CliRunner().invoke(cli_app, ["chatgpt", "on"]).exit_code == 0
    assert current_plan().path == account.path
    _sign_in(account)  # again, as after a sign-in that ended: still on
    assert current_plan() is not None
    assert CliRunner().invoke(cli_app, ["chatgpt", "off"]).exit_code == 0
    assert current_plan() is None


def test_status_names_the_models_that_stay_on_the_api_key(account):
    status = json.loads(CliRunner().invoke(cli_app, ["chatgpt", "status", "--format", "json"]).stdout)
    assert status["models"] == [MODEL]
    assert "gpt-6.3-astra" in status["not_on_plan"] and MODEL not in status["not_on_plan"]


# ── When the plan doesn't write it ───────────────────────────────────

LIMIT = {"error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}}
FAILED = [EVENTS[0], {"type": "response.failed", "sequence_number": 1, "response": {
    **EVENTS[0]["response"], "status": "failed", "error": LIMIT["error"]}}]


@pytest.mark.parametrize("how", ["refused", "failed in the stream"])
def test_at_the_usage_limit_the_api_key_answers_and_says_so(openai, account, how):
    if how == "refused":
        openai.refuses = (429, LIMIT)
    else:
        openai.plan_events = FAILED
    reply = _streamed(_model(account), [HumanMessage("Why?")])
    assert openai.payers() == ["plan", "api key"]
    assert reply.text == TEXT
    assert not paid_by_plan(reply) and "usage limit" in plan_refusal(reply)
    # The plan isn't asked again for a while, and that is said too.
    again = _streamed(_model(account), [HumanMessage("Why?")])
    assert openai.payers() == ["plan", "api key", "api key"]
    assert "usage limit" in plan_refusal(again)
    assert account.status()["state"] == "paused"


@pytest.mark.parametrize("status, body, named", [
    (400, {"error": {"code": "subscription_sharing_unsupported_capability", "message": "org-secret"}},
     "subscription_sharing_unsupported_capability"),
    (403, {"detail": "org-secret"}, "HTTP 403"), (503, {"detail": "later"}, "HTTP 503")])
def test_any_other_refusal_is_named_in_the_reason_without_a_pause(openai, account, status, body, named):
    openai.refuses = (status, body)
    reply = _streamed(_model(account), [HumanMessage("Why?")])
    assert openai.payers() == ["plan", "api key"]
    assert named in plan_refusal(reply)
    assert "org-secret" not in plan_refusal(reply)  # stored with the reply
    assert account.status()["state"] == "in use"


def test_a_connection_lost_before_any_text_is_asked_again_at_the_api_key(openai, account):
    openai.plan_events = EVENTS[:4]
    reply = _streamed(_model(account), [HumanMessage("Why?")])
    assert reply.text == TEXT and "closed before it answered" in plan_refusal(reply)


def test_a_request_too_large_for_the_plan_goes_to_the_api_key(openai, account):
    reply = _streamed(_model(account), [HumanMessage("x" * LARGEST_BODY)])
    assert openai.payers() == ["api key"] and "larger" in plan_refusal(reply)


# ── The sign-in's tokens ─────────────────────────────────────────────


def test_tokens_are_renewed_before_they_expire_and_kept_private(openai):
    account = _account(openai, expires_at=time.time() + 60, models=None)
    assert account.token() == "access-1"
    record = account.read()
    assert record["refresh_token"] == "refresh-1" and record["models"] == [MODEL]
    assert stat.S_IMODE(os.stat(account.path).st_mode) == 0o600
    assert account.token() == "access-1" and openai.renewals == 1


def test_processes_that_need_a_new_token_at_once_renew_it_once(openai):
    account = _account(openai, expires_at=0)
    script = ("import sys; from app.llm.chatgpt_plan import PlanAccount\n"
              "print(PlanAccount(sys.argv[1], issuer=sys.argv[2], api=sys.argv[2] + '/v1').token())")
    running = [subprocess.Popen([sys.executable, "-c", script, account.path, openai.url], stdout=subprocess.PIPE, text=True)
               for _ in range(4)]
    assert [p.communicate(timeout=60)[0].strip() for p in running] == ["access-1"] * 4
    assert openai.renewals == 1


def test_a_sign_in_openai_ended_is_reported_until_someone_signs_in_again(openai, caplog):
    account = _account(openai, expires_at=0)
    openai.renewal_error = (400, {"error": "invalid_grant"})
    for _ in range(2):
        reply = _streamed(_model(account), [HumanMessage("Why?")])
        assert "sign-in has ended" in plan_refusal(reply)
    assert openai.payers() == ["api key", "api key"]
    assert len(openai.forms) == 1  # not tried again
    assert "crucible chatgpt login" in caplog.text
    assert CliRunner().invoke(cli_app, ["chatgpt", "status"]).exit_code == 1


def test_a_renewal_that_fails_for_now_keeps_the_sign_in(openai):
    account = _account(openai, expires_at=0)
    openai.renewal_error = (503, {})
    assert "couldn't be renewed" in plan_refusal(_streamed(_model(account), [HumanMessage("Why?")]))
    openai.renewal_error = None
    assert paid_by_plan(_streamed(_model(account), [HumanMessage("Why?")]))


def test_models_that_could_not_be_read_do_not_turn_the_plan_off(openai):
    account = _account(openai, expires_at=0, models=None)
    openai.models = None
    assert account.offers(MODEL) and account.token() == "access-1"


def test_signing_out_ends_the_session_and_keeps_the_registration(openai, account):
    assert account.sign_out()
    assert openai.forms[-1]["path"].endswith("/revoke") and openai.forms[-1]["token"] == "refresh-0"
    assert set(account.read()) == {"client_id", "host_id", "subject"}
    assert not account.in_use


def test_new_tokens_are_stored_before_anything_else_is_asked(openai, monkeypatch):
    account = _account(openai, expires_at=0)
    monkeypatch.setattr(PlanAccount, "read_models", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        account.token()
    assert account.read()["refresh_token"] == openai.refresh_token


# ── Signing in ───────────────────────────────────────────────────────


def _browser(attempt, **answer):
    """What OpenAI sends the browser back with."""
    asked = {k: v[0] for k, v in parse_qs(urlsplit(attempt.url).query).items()}
    query = {"code": "the-code", "state": asked["state"], **answer}
    return asked, httpx.get(asked["redirect_uri"], params={k: v for k, v in query.items() if v is not None})


def _sign_in(account, subject="person", another_account=False, **answer):
    attempt = SignIn(account, another_account, claims=lambda _token, _client: {"nonce": attempt._nonce, "sub": subject})
    asked, _ = _browser(attempt, **answer)
    return asked, attempt.finish(timeout=5)


def _signed_out(openai):
    return PlanAccount(current_storage().plan_path, issuer=openai.url, api=f"{openai.url}/v1")


def test_the_first_sign_in_registers_this_install_and_stores_the_tokens(openai):
    account = _signed_out(openai)
    asked, record = _sign_in(account, client_id="oaiapp_new")
    assert asked["client_id"] == "dynamic_agent_client" and asked["agent_name_hint"] == "The Crucible"
    assert asked["redirect_uri"].startswith("http://127.0.0.1:") and asked["code_challenge_method"] == "S256"
    assert PLAN_SCOPE in asked["scope"] and asked["ext_agent_host_id"] == record["host_id"]
    exchange = openai.forms[0]
    assert exchange["client_id"] == "oaiapp_new" and exchange["redirect_uri"] == asked["redirect_uri"]
    assert record["models"] == [MODEL] and account.status() == {"state": "off", "models": [MODEL]}

    again, _ = _sign_in(account)  # a returning sign-in's answer may leave the client out
    assert again["client_id"] == "oaiapp_new" and "agent_name_hint" not in again
    assert again["ext_agent_host_id"] == asked["ext_agent_host_id"]


def test_the_answer_can_be_pasted_from_a_browser_on_another_machine(openai):
    account = _signed_out(openai)
    attempt = SignIn(account, claims=lambda *_: {"nonce": attempt._nonce, "sub": "person"})
    asked = dict(parse_qsl(urlsplit(attempt.url).query))
    assert not attempt.answer("hello\n")
    assert attempt.answer(f"{asked['redirect_uri']}?code=c&client_id=oaiapp_new&state={asked['state']}\n")
    assert attempt.finish(timeout=1)["client_id"] == "oaiapp_new"


def test_another_account_needs_to_be_asked_for(openai):
    account = _signed_out(openai)
    _sign_in(account, client_id="oaiapp_new")
    with pytest.raises(SignInFailed, match="another-account"):
        _sign_in(account, subject="someone else")
    assert account.read()["subject"] == "person"
    asked, record = _sign_in(account, subject="someone else", another_account=True, client_id="oaiapp_2")
    assert asked["client_id"] == "dynamic_agent_client"
    assert (record["client_id"], record["subject"]) == ("oaiapp_2", "someone else")


@pytest.mark.parametrize("answer, why", [
    ({"error": "access_denied", "code": None}, "access_denied"), ({"client_id": None}, "registration"),
    ({"client_id": "c", "iss": "https://elsewhere.example"}, "didn't come from OpenAI")])
def test_an_answer_without_a_usable_code_stores_nothing(openai, answer, why):
    account = _signed_out(openai)
    with pytest.raises(SignInFailed, match=why):
        _sign_in(account, **answer)
    assert account.status()["state"] == "signed out" and openai.forms == []


def test_a_sign_in_without_the_plan_permission_is_not_used(openai):
    openai.scope = "openid offline_access"
    account = _signed_out(openai)
    with pytest.raises(SignInFailed, match="paid one"):
        _sign_in(account, client_id="c")
    assert account.status()["state"] == "signed out"


def test_only_an_answer_to_this_attempt_is_taken(openai):
    account = _signed_out(openai)
    attempt = SignIn(account, claims=lambda *_: {"nonce": "another", "sub": "person"})
    _, page = _browser(attempt, state="forged", client_id="c")
    assert page.status_code == 404
    _browser(attempt, client_id="c")
    with pytest.raises(SignInFailed, match="another sign-in"):
        attempt.finish(timeout=5)


def test_the_id_token_must_be_signed_by_openai_for_this_client(monkeypatch):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    ours, theirs = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
    signing = type("Key", (), {"key": ours.public_key()})
    monkeypatch.setattr(jwt.PyJWKClient, "get_signing_key_from_jwt", lambda *_: signing)
    claims = {"iss": "https://auth.openai.com", "aud": "c", "sub": "s", "exp": time.time() + 60}

    def check(key=ours, **changed):
        return chatgpt_login.verified_claims(jwt.encode({**claims, **changed}, key, algorithm="RS256"), "c")

    assert check()["sub"] == "s"
    for wrong in ({"key": theirs}, {"aud": "another"}, {"iss": "https://elsewhere.example"}, {"exp": 1}):
        with pytest.raises(SignInFailed):
            check(**wrong)


# ── What it costs ────────────────────────────────────────────────────


def test_a_plan_paid_answer_costs_nothing_and_says_what_it_was_worth(openai, account):
    reply = _streamed(_model(account), [HumanMessage("Why?")])
    message = AIMessage(content=reply.content, name=MODEL, usage_metadata=reply.usage_metadata,
                        response_metadata=json.loads(json.dumps(reply.response_metadata)))
    m = message_metrics(message, day="2026-12-27")
    assert m["cost_usd"] == 0 and m["paid_by"] == CHATGPT_PLAN and m["api_price_usd"] > 0
    assert "ChatGPT plan" in describe(m)


def test_spend_and_the_bills_keep_plan_paid_calls_apart():
    import datetime as dt

    paid = spend._call("a", "platform", None, MODEL, "2026-12-27", "reply", 0.5, 0, 10, 10)
    on_plan = spend._call("a", "platform", None, MODEL, "2026-12-27", "reply", 0.0, 0, 10, 10, True, 0.7)
    [row] = spend.spend([paid, on_plan])
    assert (row["calls"], row["cost_usd"], row["plan_calls"], row["plan_value_usd"]) == (2, 0.5, 1, 0.7)
    day = dt.date(2026, 12, 27)
    openai_side = next(r for r in reconcile.compare([], [paid, on_plan], day, day + dt.timedelta(days=1))
                       if r["family"] == "openai")
    assert openai_side["total"]["recorded_calls"] == 1


# ── Through a whole turn ─────────────────────────────────────────────


@pytest.mark.parametrize("limited", [False, True])
def test_a_turn_records_who_paid_and_tells_the_caller_when_it_was_the_api_key(openai, account, monkeypatch, limited):
    import asyncio

    from app.llm.providers import PROVIDERS
    from app.services import arena

    monkeypatch.setenv("OPENAI_API_KEY", "sk-api")
    monkeypatch.setitem(PROVIDERS, "openai", OpenAIProvider(plan=lambda: account))
    openai.refuses = (429, LIMIT) if limited else None

    async def turn():
        async with arena.open_graph() as graph:
            events = [e async for e in arena.run_arena(graph, "Why?", "thread-1", [MODEL])]
            return events, await spend.recorded_calls(graph)

    events, [call] = asyncio.run(turn())
    [answer] = [e for e in events if e["type"] == "end"]
    assert answer["content"] == TEXT
    said = " ".join(answer["notices"])
    assert call["on_plan"] is not limited
    if limited:
        assert "was billed to the OpenAI API key: the ChatGPT plan's usage limit was reached" in said
        assert answer["metrics"]["cost_usd"] > 0
    else:
        assert "billed to the OpenAI API key" not in said
        assert answer["metrics"]["paid_by"] == CHATGPT_PLAN and call["plan_value_usd"] > 0
