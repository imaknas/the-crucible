"""Provider strategies: how each model family is constructed.

To add a provider family:
  1. add its family to FAMILY_META (label, colour, env_key) in registry.py
  2. write a ChatProvider below and register it in PROVIDERS
  3. write a ProviderSource in catalog/sources.py, so catalog-sync lists and
     probes its models
  4. add its models to MODEL_REGISTRY once the catalog has verified them
Nothing else in the app branches on the provider.
"""

import asyncio
import functools
import socket
import urllib.request
import weakref
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.runnables import Runnable

from app.llm.chatgpt_plan import PlanAccount, PlanFirst, current_plan
from app.llm.google_plan import GooglePlan, current_google_plan
from app.llm.grok_plan import GrokPlan, current_grok_plan
from app.llm.gemini_background import BackgroundInteractions
from app.llm.program_plan import plan_first
from app.llm.recovery import DEFAULT_RECOVERY, RecoveringClient, Recovery


class ChatProvider(Protocol):
    """Builds chat models for one provider family."""

    def create(self, model_id: str, api_key: Optional[str] = None, effort: Optional[str] = None) -> BaseChatModel:
        """A client for `model_id` (the provider's own model name), using
        `api_key` (None: the SDK reads its environment variable), at the
        provider's reasoning-effort level `effort` (None: the model's
        default; llm/effort.py says which levels a model takes)."""
        ...

    def with_web_search(self, llm: BaseChatModel) -> Runnable:
        """`llm` with the provider's native web-search tool bound."""
        ...

    def billed_searches(self, message: Any) -> int:
        """How many web searches the provider bills for this reply, counted
        the way its bill counts them (0 for a reply that searched nothing)."""
        ...


def _blocks(message: Any, kind: str) -> list:
    content = getattr(message, "content", None)
    return [b for b in content if isinstance(b, dict) and b.get("type") == kind] if isinstance(content, list) else []


def billed_searches(message: Any, model: Optional[str]) -> int:
    """The web searches a reply by `model` is billed for; 0 when the model's
    family is unknown."""
    from app.registry import family_of

    provider = PROVIDERS.get(family_of(model) or "")
    return provider.billed_searches(message) if provider else 0


# Every turn re-sends the whole conversation, so the prefix is cached: a
# breakpoint on the last block (what the API's automatic caching does) makes
# the next turn read everything up to here at ~0.1x the input price, for a
# ~1.25x write on what is new. Prefixes under the model's minimum (4,096
# tokens on Haiku 4.5, 1,024 on Sonnet 5) are simply not cached, at no cost.
CACHE_CONTROL = {"type": "ephemeral"}
# Opens the block that carries context for one request only (the time,
# recalled excerpts). It follows the question, and the cache breakpoint goes
# on the block before it: the next turn's history contains the question but
# not this block, so a breakpoint on it would be written and never read.
REQUEST_NOTES_HEADER = "[Context for this request only]"


def mark_cache_breakpoint(messages: list) -> None:
    """Put one cache breakpoint on the last block that the next request will
    repeat: the last block of the last message, or the one before it when
    the last block is per-request context."""
    if not messages:
        return
    last = messages[-1]
    content = last.get("content")
    if isinstance(content, str):
        content = last["content"] = [{"type": "text", "text": content}]
    if not isinstance(content, list) or not content:
        return
    index = len(content) - 1
    block = content[index]
    if index > 0 and isinstance(block, dict) and str(block.get("text", "")).startswith(REQUEST_NOTES_HEADER):
        index -= 1
    if isinstance(content[index], dict):
        content[index]["cache_control"] = CACHE_CONTROL


@functools.lru_cache(maxsize=1)
def _caching_chat_anthropic():
    from langchain_anthropic import ChatAnthropic

    class CachingChatAnthropic(ChatAnthropic):
        """ChatAnthropic that marks every request's reusable prefix for
        caching, and may ask for a longer output when it streams."""

        streamed_max_tokens: Optional[int] = None

        def _get_request_payload(self, input_, *, stop=None, **kwargs):
            payload = super()._get_request_payload(input_, stop=stop, **kwargs)
            if self.streamed_max_tokens and _streamed(payload):
                payload["max_tokens"] = self.streamed_max_tokens
            mark_cache_breakpoint(payload.get("messages") or [])
            return payload

    return CachingChatAnthropic


def split_request_notes(messages: list, role: str = "system") -> None:
    """Move a trailing per-request block out of the last user message into a
    message of its own. OpenAI (GPT-5.6+) places its implicit cache
    breakpoint at the end of the latest user message; with the per-request
    block inside it, the next turn never matched and every turn re-wrote the
    whole prefix at 1.25x. A trailing system message is not a breakpoint, so
    the breakpoint lands after the question, which the next turn repeats."""
    if not messages:
        return
    last = messages[-1]
    content = last.get("content")
    if last.get("role") != "user" or not isinstance(content, list) or len(content) < 2:
        return
    block = content[-1]
    text = block.get("text") if isinstance(block, dict) else None
    if not (isinstance(text, str) and text.startswith(REQUEST_NOTES_HEADER)):
        return
    last["content"] = content[:-1]
    messages.append({"role": role, "content": text})


@functools.lru_cache(maxsize=1)
def _caching_chat_openai():
    from langchain_openai import ChatOpenAI

    class CachingChatOpenAI(ChatOpenAI):
        """ChatOpenAI whose requests keep the implicit cache breakpoint
        reusable, and whose streamed replies come from the Responses API."""

        def _get_request_payload(self, input_, *, stop=None, **kwargs):
            payload = super()._get_request_payload(input_, stop=stop, **kwargs)
            if isinstance(payload.get("messages"), list):
                split_request_notes(payload["messages"])
            elif isinstance(payload.get("input"), list):  # Responses API
                split_request_notes(payload["input"], role="developer")
            return payload

        def _use_responses_api(self, payload):
            return _streamed(payload) or super()._use_responses_api(payload)

        def _stream(self, *args, **kwargs):
            return super()._stream(*args, **{**kwargs, "stream": True})

        async def _astream(self, *args, **kwargs):
            async for chunk in super()._astream(*args, **{**kwargs, "stream": True}):
                yield chunk

    return CachingChatOpenAI


# A streamed reply whose connection dies can be fetched whole once the
# provider has finished it, but only from the Responses API, which stores
# answers under an id (llm/recovery.py). So every streamed call to OpenAI and
# xAI goes there. (OpenAI's Chat Completions stream also gave a request's
# usage twice, which LangChain added up; a Responses stream gives it once.)
def _streamed(payload: Mapping[str, Any]) -> bool:
    return bool(payload.get("stream"))


def _recovering(llm: Any, recovery: Recovery) -> Any:
    """`llm` with its streamed replies completed after a broken connection.
    (Both providers are built with `stream_chunk_timeout=None`: LangChain
    ends an async stream silent for 120 s, which a reasoning model is, and a
    reply being fetched too. CallTimeout is the limit.)"""
    for name in ("root_client", "root_async_client"):
        if (client := getattr(llm, name)) is not None:
            setattr(llm, name, RecoveringClient(client, recovery))
    return llm


@dataclass(frozen=True)
class CallTimeout:
    """How long a client waits on the provider.

    LangChain passes ``timeout=None`` to every SDK, which means no limit at
    all: a provider that stopped sending mid-reply (xAI did, 2026-12-02: a
    synthesis streamed about 1 MB, then nothing, the connection left open)
    held the call, and the worker thread running it, until the process
    ended. ``read`` is the longest a streamed call may receive nothing, and
    so the longest a call without streaming may take. It sits well above the
    longest wait for a first word on record (Grok 4.7 at medium effort, 801
    s; reasoning streams nothing while it thinks). A reply that stops after
    it began is caught much sooner, by the turn itself (chat.STALL_SECONDS).
    Google's client takes one deadline for the whole call, so there ``read``
    bounds the call."""

    read: float = 1800.0
    connect: float = 10.0

    @property
    def unstreamed(self) -> float:
        """When a call without streaming is given up (``unstreamed``): a
        little before the client would."""
        return self.read - min(60.0, self.read / 4)

    def httpx(self):
        import httpx

        return httpx.Timeout(self.read, connect=self.connect)


DEFAULT_CALL_TIMEOUT = CallTimeout()


@dataclass(frozen=True)
class KeepAlive:
    """How a client notices that its connection to the provider died.

    A connection can go silent for good without closing: the provider writes
    the whole answer and bills it, and none of it arrives (Grok 4.7 and GPT-6.3
    Astra, 2026-12-24). The operating system probes a connection that has been
    idle for ``idle`` seconds, and gives it up after ``count`` probes,
    ``interval`` seconds apart, went unanswered. A model that thinks in
    silence is not affected: its provider's server answers the probes.

    langchain-openai gives up after 30 s without an answer, which loses a
    paid reply to a short network outage; langchain-xai and Google's client
    set no probes, so a dead connection was noticed only by
    chat.STALL_SECONDS or the call's own limit. Anthropic's SDK
    sets its own (five minutes of probes). A reply from OpenAI or xAI whose
    connection was given up is then fetched (llm/recovery.py); any other is
    reported as "Request timed out."."""

    idle: int = 60
    interval: int = 30
    count: int = 8

    def socket_options(self) -> list[tuple[int, int, int]]:
        # The idle time's option is called TCP_KEEPALIVE on macOS.
        named = (("TCP_KEEPIDLE", self.idle), ("TCP_KEEPALIVE", self.idle),
                 ("TCP_KEEPINTVL", self.interval), ("TCP_KEEPCNT", self.count))
        return [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
                *((socket.IPPROTO_TCP, getattr(socket, name), value) for name, value in named if hasattr(socket, name))]


DEFAULT_KEEP_ALIVE = KeepAlive()


def _behind_proxy() -> bool:
    # A client given socket options stops reading the proxy settings, so
    # behind a proxy the SDK's own client is kept.
    return bool(urllib.request.getproxies())


async def unstreamed(call: Awaitable[Any], model_id: str, timeout: CallTimeout = DEFAULT_CALL_TIMEOUT) -> Any:
    """Await a call that isn't streamed (``ainvoke`` from a helper: a review,
    a check, a summary), giving up a little before the client would.

    Nothing of such a call arrives until its answer is complete, and every
    SDK sends a request that got no answer again, twice
    (tests/test_call_timeout.py): left to the client, a hung call waited
    three times its limit and could be billed three times. Cancelled first,
    the request is not sent again."""
    seconds = timeout.unstreamed
    try:
        async with asyncio.timeout(seconds):
            return await call
    except TimeoutError:
        raise TimeoutError(f"{model_id} gave no answer within {seconds / 60:.0f} minutes.") from None


def _key(name: str, api_key: Optional[str]) -> dict:
    return {name: api_key} if api_key else {}


def _effort(effort: Optional[str]) -> dict:
    # All four LangChain clients take `reasoning_effort` and put it where
    # their API wants it: OpenAI `reasoning_effort` (Responses: `reasoning`),
    # Anthropic `output_config.effort`, Google `thinking_level` (never a
    # thinking budget), xAI `reasoning_effort` in the body. Unset, nothing is sent.
    return {"reasoning_effort": effort} if effort else {}


class OpenAIProvider:
    def __init__(self, timeout: CallTimeout = DEFAULT_CALL_TIMEOUT, keep_alive: KeepAlive = DEFAULT_KEEP_ALIVE,
                 recovery: Recovery = DEFAULT_RECOVERY, plan: Callable[[], Optional[PlanAccount]] = current_plan):
        self.timeout = timeout
        self.keep_alive = keep_alive
        self.recovery = recovery
        # The ChatGPT sign-in whose plan writes answers before the API key does.
        self.plan = plan

    def create(self, model_id: str, api_key: Optional[str] = None, effort: Optional[str] = None) -> BaseChatModel:
        probes = {} if _behind_proxy() else {"http_socket_options": self.keep_alive.socket_options()}
        llm = _caching_chat_openai()(model=model_id, timeout=self.timeout.httpx(), stream_chunk_timeout=None, **probes,
                                     **_key("api_key", api_key), **_effort(effort))
        llm = _recovering(llm, self.recovery)
        if plan := self.plan():
            llm.root_client = PlanFirst(llm.root_client, plan)
        return llm

    def with_web_search(self, llm: Any) -> Runnable:
        return llm.bind_tools([{"type": "web_search_preview"}])

    def billed_searches(self, message: Any) -> int:
        # Billed per search; opening a page or finding in it is free (each
        # day's search actions equal the bill's "web search tool calls",
        # 2026-11-28 to 12-06).
        return sum(1 for b in _blocks(message, "web_search_call") if (b.get("action") or {}).get("type") == "search")


# The Anthropic API needs max_tokens, and LangChain sends 4,096 for a model
# it has no profile of. That counts thinking and server-tool turns too: a
# Fable 5.2 review at high effort with web search spent it all on searching
# and thinking and stopped (max_tokens) before writing a word, at $0.50.
# So a streamed call, which every answer is, asks for the model's own output
# limit from the catalog. A call that doesn't stream (the helpers) asks for no
# more than the Anthropic SDK lets it (above about 21,333 tokens it refuses).
# Answers had that cap too until 2026-12-26: at high effort 14 of 26 Sonnet
# answers stopped at 20,000 tokens, 11 of them before writing a word.
ANTHROPIC_MAX_TOKENS = 20_000


class AnthropicProvider:
    def __init__(self, catalog: Optional[Callable[[], Mapping[str, Any]]] = None,
                 timeout: CallTimeout = DEFAULT_CALL_TIMEOUT):
        # What the catalog knows about each model; the committed catalog by default.
        self._catalog = catalog
        self.timeout = timeout

    def _entry(self, model_id: str) -> Any:
        if self._catalog is None:
            from app.catalog import load_catalog

            return load_catalog().get(model_id)
        return self._catalog().get(model_id)

    def output_limit(self, model_id: str) -> Optional[int]:
        entry = self._entry(model_id)
        return getattr(entry, "output_limit", None) if entry else None

    def create(self, model_id: str, api_key: Optional[str] = None, effort: Optional[str] = None) -> BaseChatModel:
        limit = self.output_limit(model_id)
        limits = {"max_tokens": min(limit, ANTHROPIC_MAX_TOKENS), "streamed_max_tokens": limit} if limit else {}
        # LangChain takes one number here (connect, read and write alike).
        return _caching_chat_anthropic()(model=model_id, timeout=self.timeout.read, **_key("api_key", api_key),
                                         **_effort(effort), **limits)

    def with_web_search(self, llm: Any) -> Runnable:
        # Models without code execution (e.g. Haiku 4.5) reject the dynamic-
        # filtering search tool unless it is called directly; the catalog says
        # which models have it, and unknown models get the safe direct form.
        from app.catalog import load_catalog
        from app.catalog.sources import anthropic_web_search_tool

        entry = load_catalog().get(getattr(llm, "model", ""))
        code_execution = entry.capabilities.get("code_execution") if entry else None
        return llm.bind_tools([anthropic_web_search_tool(code_execution)])

    def billed_searches(self, message: Any) -> int:
        # Each search is one use. Searches run from code execution
        # (programmatic tool calling) don't show in the reply, so this can
        # be short of the bill.
        return sum(1 for b in _blocks(message, "server_tool_use") if b.get("name") == "web_search")


# Gemini 3.6+ ignores sampling parameters and the upcoming models reject
# requests that carry them, but langchain-google-genai fills in
# temperature=1.0 for every Gemini 3+ id. Leave the three out of the request
# so the model uses its own defaults. (Thinking depth is `thinking_level`;
# `thinking_budget` is rejected too, and nothing here sets it.)
SAMPLING_PARAMETERS = ("temperature", "top_p", "top_k")


@functools.lru_cache(maxsize=1)
def _chat_google():
    from langchain_google_genai import ChatGoogleGenerativeAI

    class SamplingFreeChatGoogle(ChatGoogleGenerativeAI):
        """ChatGoogleGenerativeAI that never sends temperature, top_p or top_k."""

        def _build_base_generation_config(self, stop, **kwargs):
            config = super()._build_base_generation_config(stop, **kwargs)
            for name in SAMPLING_PARAMETERS:
                config.pop(name, None)
            return config

    return SamplingFreeChatGoogle


@functools.lru_cache(maxsize=1)
def _long_chat_google():
    from langchain_google_genai import chat_models

    class LongAnswerChatGoogle(_chat_google()):
        """Streams from the Interactions API, as an answer written in the
        background at Google (llm/gemini_background.py), of up to
        `streamed_output_tokens`. A call without streaming (the helpers)
        goes to generateContent like any other Gemini model's."""

        streamed_output_tokens: int
        recovery: Any = None

        def _stream(self, *args, **kwargs):
            # The package keeps the resource it calls beside the client.
            interactions, _ = chat_models._get_scoped_interactions_client(self)
            if not isinstance(interactions, BackgroundInteractions):
                self._client_cleanup._private_sync_interactions = BackgroundInteractions(
                    interactions, self, self.recovery)
            return super()._stream(*args, **{**kwargs, "use_interactions_api": True, "store": True,
                                             "max_output_tokens": self.streamed_output_tokens})

    return LongAnswerChatGoogle


@functools.lru_cache(maxsize=1)
def _probing_transport():
    import httpx  # what google-genai runs on

    class ProbingTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
        """Connections with socket options, for both of google-genai's
        clients: ChatGoogleGenerativeAI gives them the same arguments, and
        httpx has one transport for each kind. Async connections belong to
        the event loop that opened them, so each loop has its own, as
        google-genai's own client does."""

        def __init__(self, options: list[tuple[int, int, int]]):
            self.options = options
            self.sync = httpx.HTTPTransport(socket_options=options)
            self._by_loop: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

        @property
        def asynchronous(self):
            """The running event loop's transport."""
            loop = asyncio.get_running_loop()
            if loop not in self._by_loop:
                self._by_loop[loop] = httpx.AsyncHTTPTransport(socket_options=self.options)
            return self._by_loop[loop]

        def handle_request(self, request):
            return self.sync.handle_request(request)

        async def handle_async_request(self, request):
            return await self.asynchronous.handle_async_request(request)

        def close(self):
            self.sync.close()

        async def aclose(self):
            await self.asynchronous.aclose()

    return ProbingTransport


_plan_first = functools.lru_cache(maxsize=4)(plan_first)


def _offered_long_output(model_id: str) -> Optional[int]:
    from app.registry import MODEL_REGISTRY

    return MODEL_REGISTRY.get(model_id, {}).get("long_output")


# Asked to think this hard, a Gemini model with a `long_output` (registry)
# answers in the background. Without, it answers from generateContent, whose
# first word comes two to four seconds sooner and whose text arrives in small
# pieces, not about one a second.
BACKGROUND_EFFORTS = ("medium", "high", "xhigh")


class GoogleProvider:
    """Gemini models. An answer worth a long think is written in the
    background at Google (llm/gemini_background.py), so it can neither run
    out of room before its first word nor be lost with the connection."""

    def __init__(self, timeout: CallTimeout = DEFAULT_CALL_TIMEOUT, keep_alive: KeepAlive = DEFAULT_KEEP_ALIVE,
                 recovery: Recovery = DEFAULT_RECOVERY,
                 long_output: Callable[[str], Optional[int]] = _offered_long_output,
                 plan: Callable[[], Optional[GooglePlan]] = current_google_plan):
        self.timeout = timeout
        self.keep_alive = keep_alive
        self.recovery = recovery
        self.long_output = long_output
        # The Google AI plan that writes answers before the API key does.
        self.plan = plan

    def create(self, model_id: str, api_key: Optional[str] = None, effort: Optional[str] = None) -> BaseChatModel:
        # A deadline for the whole call (google-genai also sends it to the
        # server as X-Server-Timeout).
        probes = {} if _behind_proxy() else {
            "client_args": {"transport": _probing_transport()(self.keep_alive.socket_options())}}
        made, options = _chat_google(), {}
        if effort in BACKGROUND_EFFORTS and (limit := self.long_output(model_id)):
            made, options = _long_chat_google(), {"streamed_output_tokens": limit, "recovery": self.recovery}
        # Antigravity names a model with its effort, so one asked at no
        # particular effort has no name there.
        if effort and (plan := self.plan()):
            made, options = _plan_first(made), {**options, "plan": plan, "plan_model": model_id, "plan_effort": effort}
        return made(model=model_id, **options, timeout=self.timeout.read, **probes, **_key("google_api_key", api_key),
                    **_effort(effort))

    def with_web_search(self, llm: Any) -> Runnable:
        return llm.bind_tools([{"google_search": {}}])

    def billed_searches(self, message: Any) -> int:
        # The queries Google ran for the reply. The first 5,000 grounded
        # requests a month are free, so prices.json has no per-search price
        # for Gemini and these cost nothing in a reply's metrics.
        grounding = (getattr(message, "response_metadata", None) or {}).get("grounding_metadata") or {}
        return len(grounding.get("web_search_queries") or [])


# xAI caches the longest run of leading messages that matches an earlier
# request exactly (https://docs.x.ai/developers/advanced-api-usage/prompt-caching/how-it-works),
# so a per-request block inside the question has the same effect as on
# OpenAI: the next turn's copy of that message differs, and nothing after the
# previous answer's prompt is reused. xAI accepts system messages anywhere in
# a conversation ("No role order limitation", https://docs.x.ai/developers/models)
# and documents only system/user/assistant roles, so the moved block is a
# system message on both of its APIs.
@functools.lru_cache(maxsize=1)
def _caching_chat_xai():
    from langchain_xai import ChatXAI

    class CachingChatXAI(ChatXAI):
        """ChatXAI whose requests keep the reusable prefix intact, and whose
        streamed replies come from the Responses API."""

        def _get_request_payload(self, input_, *, stop=None, **kwargs):
            payload = super()._get_request_payload(input_, stop=stop, **kwargs)
            if isinstance(payload.get("messages"), list):
                split_request_notes(payload["messages"])
            elif isinstance(payload.get("input"), list):  # Responses API
                split_request_notes(payload["input"])
            return payload

        def _use_responses_api(self, payload):
            return _streamed(payload) or super()._use_responses_api(payload)

        def _stream(self, *args, **kwargs):
            return super()._stream(*args, **{**kwargs, "stream": True})

        async def _astream(self, *args, **kwargs):
            async for chunk in super()._astream(*args, **{**kwargs, "stream": True}):
                yield chunk

    return CachingChatXAI


class XAIProvider:
    """Grok models through langchain-xai.

    Streamed calls go to the Responses API (see _streamed), where xAI's
    search tool lives too. Helper calls, which don't stream, go to
    chat/completions, except for a model the catalog probe found answering
    only on the Responses API."""

    def __init__(self, catalog: Optional[Callable[[], Mapping[str, Any]]] = None,
                 timeout: CallTimeout = DEFAULT_CALL_TIMEOUT, keep_alive: KeepAlive = DEFAULT_KEEP_ALIVE,
                 recovery: Recovery = DEFAULT_RECOVERY,
                 plan: Callable[[], Optional[GrokPlan]] = current_grok_plan):
        # What the catalog knows about each model; the committed catalog by default.
        self._catalog = catalog
        # The X subscription that writes answers before the API key does.
        self.plan = plan
        self.timeout = timeout
        self.keep_alive = keep_alive
        self.recovery = recovery

    def _entry(self, model_id: str) -> Any:
        if self._catalog is None:
            from app.catalog import load_catalog

            return load_catalog().get(model_id)
        return self._catalog().get(model_id)

    def _http_clients(self) -> dict:
        """The HTTP clients ChatXAI is given: it ignores `http_socket_options`."""
        if _behind_proxy():
            return {}
        import httpx2  # what the OpenAI SDK, which ChatXAI calls through, runs on

        options = self.keep_alive.socket_options()
        # The timeout goes with each request (the SDK's own).
        return {
            "http_client": httpx2.Client(
                transport=httpx2.HTTPTransport(socket_options=options), follow_redirects=True),
            "http_async_client": httpx2.AsyncClient(
                transport=httpx2.AsyncHTTPTransport(socket_options=options), follow_redirects=True),
        }

    def create(self, model_id: str, api_key: Optional[str] = None, effort: Optional[str] = None) -> BaseChatModel:
        entry = self._entry(model_id)
        responses_only = bool(entry and entry.capabilities.get("api") == "responses")
        made, options = _caching_chat_xai(), {}
        if effort and (plan := self.plan()):
            made, options = _plan_first(made), {"plan": plan, "plan_model": model_id, "plan_effort": effort}
        llm = made(
            model=model_id,
            **options,
            timeout=self.timeout.httpx(),
            stream_chunk_timeout=None,
            **self._http_clients(),
            **_key("api_key", api_key),
            **({"use_responses_api": True} if responses_only else {}),
            **_effort(effort),
        )
        return _recovering(llm, self.recovery)

    def with_web_search(self, llm: Any) -> Runnable:
        from app.catalog.sources import XAI_WEB_SEARCH_TOOL

        return llm.bind_tools([dict(XAI_WEB_SEARCH_TOOL)])

    def billed_searches(self, message: Any) -> int:
        # Every search step is billed, opening a page and finding in it
        # included (they add up to the bill's "Web searches" on 2026-12-04
        # and 12-06).
        return len(_blocks(message, "web_search_call"))


# Keyed by MODEL_REGISTRY[...]["family"].
PROVIDERS: dict[str, ChatProvider] = {
    "openai": OpenAIProvider(),
    "anthropic": AnthropicProvider(),
    "google": GoogleProvider(),
    "xai": XAIProvider(),
}
