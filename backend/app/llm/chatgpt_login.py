"""Signing in to ChatGPT, so OpenAI answers can use the person's plan
(llm/chatgpt_plan.py). The browser is sent to OpenAI, which registers this
install on the first sign-in, asks for consent, and comes back to a listener
on 127.0.0.1 with a code to exchange for tokens
(https://developers.openai.com/siwc/token-sharing-open-source/sign-in)."""

import base64
import hashlib
import secrets
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from app.llm.chatgpt_plan import ISSUER, PLAN_SCOPE, RESOURCE, PlanAccount

AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
REGISTER = "dynamic_agent_client"
APP_NAME = "The Crucible"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
CALLBACK = "/auth/callback"


class SignInFailed(Exception):
    pass


def verified_claims(id_token: str, client_id: str) -> Mapping[str, Any]:
    """The ID token's claims, once OpenAI's signature, the issuer, the
    audience and the expiry were checked."""
    import jwt

    try:
        key = jwt.PyJWKClient(JWKS_URL, timeout=30).get_signing_key_from_jwt(id_token)
        return jwt.decode(id_token, key.key, algorithms=["RS256"], audience=client_id, issuer=ISSUER)
    except jwt.PyJWTError as error:
        raise SignInFailed(f"OpenAI's proof of who signed in didn't check out ({type(error).__name__}).") from None


class SignIn:
    """One attempt: open ``url`` in a browser, then ``finish()``. A later
    sign-in is for the account of the first one unless ``another_account``."""

    def __init__(self, account: PlanAccount, another_account: bool = False,
                 claims: Callable[[str, str], Mapping[str, Any]] = verified_claims):
        self._account, self._claims = account, claims
        self._state, self._nonce, self._verifier = (secrets.token_urlsafe(32) for _ in range(3))
        self._answer: dict[str, str] = {}
        self._answered = threading.Event()
        self._server = HTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self._server.serve_forever, name="chatgpt-sign-in", daemon=True).start()
        self._redirect = f"http://127.0.0.1:{self._server.server_port}{CALLBACK}"
        with account.change() as record:
            # This install's own id, the same at every sign-in.
            self._host_id = record.setdefault("host_id", f"urn:uuid:{uuid.uuid4()}")
            self._client_id: Optional[str] = None if another_account else record.get("client_id")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self._verifier.encode()).digest()).rstrip(b"=").decode()
        self.url = f"{AUTHORIZE_URL}?" + urlencode({
            "client_id": self._client_id or REGISTER, **({} if self._client_id else {"agent_name_hint": APP_NAME}),
            "ext_agent_host_id": self._host_id, "response_type": "code", "redirect_uri": self._redirect,
            "scope": SCOPES, "resource": RESOURCE, "state": self._state, "nonce": self._nonce,
            "code_challenge_method": "S256", "code_challenge": challenge})

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        attempt = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                ours = attempt.answer(self.path)
                self.send_response(200 if ours else 404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"You can close this page and go back to The Crucible." if ours else b"Not found")

            def log_message(self, *_args: Any) -> None:
                pass  # the request line holds the code

        return Handler

    def answer(self, address: str) -> bool:
        """Take the address OpenAI sent the browser back to: from the
        listener, or pasted by a person whose browser runs on another
        machine. Whether it answers this attempt: anything can send a
        browser here, but only OpenAI's answer carries the attempt's state."""
        where = urlsplit(address.strip())
        query = dict(parse_qsl(where.query))
        ours = where.path == CALLBACK and secrets.compare_digest(
            query.get("state", "").encode(), self._state.encode())
        if ours and not self._answered.is_set():
            self._answer = query
            self._answered.set()
        return ours

    def finish(self, timeout: float = 600.0) -> dict[str, Any]:
        """Wait for the browser, then store the sign-in. The stored record."""
        try:
            if not self._answered.wait(timeout):
                raise SignInFailed(f"Nobody finished signing in within {timeout / 60:.0f} minutes.")
        finally:
            self._server.shutdown()
            self._server.server_close()
        answer = self._answer
        if answer.get("iss", ISSUER) != ISSUER:
            raise SignInFailed("The browser's answer didn't come from OpenAI.")
        if answer.get("error"):
            raise SignInFailed(f"OpenAI answered: {answer.get('error_description') or answer['error']}")
        client_id = answer.get("client_id") or self._client_id
        if not client_id or not answer.get("code"):
            raise SignInFailed("OpenAI's answer holds no registration or no code. Try again.")
        if self._client_id and client_id != self._client_id:
            raise SignInFailed("OpenAI answered for another registration than this install's. Try again.")
        return self._exchange(client_id, answer["code"])

    def _exchange(self, client_id: str, code: str) -> dict[str, Any]:
        response = self._account.oauth("token", grant_type="authorization_code", client_id=client_id, code=code,
                                       code_verifier=self._verifier, redirect_uri=self._redirect, resource=RESOURCE)
        if response.status_code != 200:
            raise SignInFailed(f"OpenAI refused the sign-in (HTTP {response.status_code}).")
        tokens = response.json()
        claims = self._claims(tokens["id_token"], client_id)
        if claims.get("nonce") != self._nonce:
            raise SignInFailed("OpenAI's answer belongs to another sign-in. Try again.")
        if PLAN_SCOPE not in tokens.get("scope", "").split() or not tokens.get("refresh_token"):
            raise SignInFailed("Signed in, but without permission to use the ChatGPT plan: allow it when asked, "
                               "and check that the plan is a paid one (Go, Plus, Pro or Business).")
        with self._account.change() as record:
            if self._client_id and record.get("subject") not in (None, claims["sub"]):
                raise SignInFailed("That is another ChatGPT account than before: sign in with --another-account to use it.")
            record.update(client_id=client_id, subject=claims["sub"], email=claims.get("email"))
            self._account.keep(record, tokens)
        self._account.read_models(tokens["access_token"])
        return self._account.read()
