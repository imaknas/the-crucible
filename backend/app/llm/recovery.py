"""Fetching a reply whose connection died before all of it arrived.

A connection can go silent while the provider writes the whole answer and
bills it. On the Responses API, OpenAI and xAI keep a finished answer under
the id their stream begins with, so a stream that breaks off is completed
from there: the caller sees the rest of the answer as the events it would
have been streamed as, and nothing is asked (or billed) twice.

Measured 2026-12-24 with a connection frozen mid-answer: both providers
finished and stored it. Until it is finished, xAI answers 404 for its id. A
provider that notices the connection close stops writing and stores nothing;
that reply stays 404 and the original error is raised after ``wait``.

An answer that arrived is deleted at the provider, which would otherwise
keep it for 30 days.

OpenAI's background mode, which could resume a stream anywhere, held the
first word back by 7 to 12 seconds where a plain call took 0.5 to 2.5."""

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterator, Optional

log = logging.getLogger(__name__)

FINISHED = ("completed", "incomplete", "failed", "cancelled")
LAST_EVENTS = tuple(f"response.{status}" for status in FINISHED)


@dataclass(frozen=True)
class Recovery:
    """How a broken-off reply is asked for. ``wait`` is how long the provider
    gets to finish it; with the time a dead connection takes to be noticed
    (providers.KeepAlive) it stays under chat.STALL_SECONDS, after which the
    turn has given the reply up."""

    wait: float = 480.0
    first_pause: float = 2.0
    longest_pause: float = 15.0
    call_timeout: float = 30.0
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    async_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    def pauses(self) -> Iterator[float]:
        """How long to wait before each try, until ``wait`` is used up."""
        deadline, pause = self.clock() + self.wait, self.first_pause
        while (left := deadline - self.clock()) > 0:
            yield min(pause, left)
            pause = min(pause * 2, self.longest_pause)


DEFAULT_RECOVERY = Recovery()


class AnswerChanged(RuntimeError):
    """The stored answer doesn't continue the text that arrived."""


class Received:
    """What of a reply has arrived, and the events that are still missing."""

    def __init__(self) -> None:
        self.response_id: Optional[str] = None
        self.finished = False
        self._indexes: dict[str, int] = {}  # item id -> output_index
        self._done: set[str] = set()
        self._text: dict[tuple[str, int], str] = {}
        self._text_done: set[tuple[str, int]] = set()
        self._annotations: dict[tuple[str, int], int] = {}

    def note(self, event: Any) -> None:
        kind = event.type
        if kind == "response.created":
            self.response_id = event.response.id
        elif kind in LAST_EVENTS:
            self.finished = True
        elif kind == "response.output_item.added":
            self._indexes.setdefault(event.item.id, event.output_index)
        elif kind == "response.output_item.done":
            self._indexes.setdefault(event.item.id, event.output_index)
            self._done.add(event.item.id)
        elif kind.startswith("response.output_text."):
            part = (event.item_id, event.content_index)
            self._indexes.setdefault(event.item_id, event.output_index)
            if kind.endswith(".delta"):
                self._text[part] = self._text.get(part, "") + event.delta
            elif kind.endswith(".annotation.added"):
                self._annotations[part] = self._annotations.get(part, 0) + 1
            elif kind.endswith(".done"):
                self._text_done.add(part)

    def missing(self, response: Any) -> list[Any]:
        """The events between what arrived and the end of ``response``."""
        events: list[Any] = []
        for item in response.output:
            seen = item.id in self._indexes
            index = self._indexes.setdefault(item.id, max(self._indexes.values(), default=-1) + 1)
            if item.id in self._done:
                continue
            if not seen:
                events.append(_event("response.output_item.added", output_index=index, item=item))
            if item.type == "message":
                events += self._missing_text(item, index)
            events.append(_event("response.output_item.done", output_index=index, item=item))
        return [*events, _event(f"response.{response.status}", response=response)]

    def _missing_text(self, item: Any, index: int) -> Iterator[Any]:
        for n, part in enumerate(item.content):
            key, where = (item.id, n), {"item_id": item.id, "output_index": index, "content_index": n}
            if part.type != "output_text":
                yield _event("response.refusal.done", refusal=part.refusal, **where)
                continue
            arrived = self._text.get(key, "")
            if not part.text.startswith(arrived):
                raise AnswerChanged(f"The stored answer {self.response_id} doesn't continue the text that arrived.")
            if rest := part.text[len(arrived):]:
                yield _event("response.output_text.delta", delta=rest, **where)
            for annotation in (part.annotations or [])[self._annotations.get(key, 0):]:
                yield _event("response.output_text.annotation.added", annotation=annotation, **where)
            if key not in self._text_done:
                yield _event("response.output_text.done", text=part.text, **where)


def _event(kind: str, **fields: Any) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(type=kind, **fields)


def _broke_off(error: Exception) -> bool:
    import openai

    return isinstance(error, openai.APIConnectionError)  # a timeout is one too


def _worth_another_try(error: Exception) -> bool:
    """Still no connection, not finished yet (xAI's 404), or a passing
    refusal; a wrong key and the like are not."""
    import openai

    return _broke_off(error) or (
        isinstance(error, openai.APIStatusError) and (error.status_code in (404, 408, 409, 429) or error.status_code >= 500))


def _ended_early() -> Exception:
    return ConnectionError("The connection closed before the reply was complete.")


class RecoveringClient:
    """An OpenAI SDK client (sync or async) whose streamed Responses calls
    are completed after a broken connection. Everything else is the client's."""

    def __init__(self, client: Any, recovery: Recovery = DEFAULT_RECOVERY):
        import openai

        self._wrapped = client
        streams = _AsyncResponses if isinstance(client, openai.AsyncOpenAI) else _Responses
        self.responses = streams(client, recovery)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


class _Responses:
    def __init__(self, client: Any, recovery: Recovery):
        self._client, self._recovery = client, recovery

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client.responses, name)

    def create(self, **payload: Any) -> Any:
        answer = self._client.responses.create(**payload)
        return _Stream(answer, self._client, self._recovery) if payload.get("stream") else answer


class _Stream:
    def __init__(self, stream: Any, client: Any, recovery: Recovery):
        self._stream, self._recovery = stream, recovery
        self._stored = client.with_options(max_retries=0, timeout=recovery.call_timeout).responses

    def __enter__(self) -> "_Stream":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._stream.close()

    def __iter__(self) -> Iterator[Any]:
        received = Received()
        try:
            for event in self._stream:
                received.note(event)
                yield event
            broken: Optional[Exception] = None if received.finished else _ended_early()
        except Exception as error:
            if not _broke_off(error):
                raise
            broken = error
        if broken and not received.finished:
            if not received.response_id:
                raise broken
            yield from received.missing(self._fetch(received.response_id, broken))
        # On a thread of its own: deleting takes about a second, and the reply
        # is complete.
        threading.Thread(target=self._forget, args=(received.response_id,), name="forget-reply").start()

    def _fetch(self, response_id: str, broken: Exception) -> Any:
        log.warning("Connection lost mid-reply (%s); asking for the finished answer %s", broken, response_id)
        for pause in self._recovery.pauses():
            self._recovery.sleep(pause)
            try:
                response = self._stored.retrieve(response_id)
            except Exception as error:
                if not _worth_another_try(error):
                    raise broken from error
                continue
            if response.status in FINISHED:
                log.warning("Fetched the finished answer %s", response_id)
                return response
        raise broken

    def _forget(self, response_id: Optional[str]) -> None:
        if not response_id:
            return
        try:
            self._stored.delete(response_id)
        except Exception as error:
            log.warning("Could not delete the stored answer %s: %s", response_id, error)


class _AsyncResponses:
    def __init__(self, client: Any, recovery: Recovery):
        self._client, self._recovery = client, recovery

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client.responses, name)

    async def create(self, **payload: Any) -> Any:
        answer = await self._client.responses.create(**payload)
        return _AsyncStream(answer, self._client, self._recovery) if payload.get("stream") else answer


class _AsyncStream:
    def __init__(self, stream: Any, client: Any, recovery: Recovery):
        self._stream, self._recovery = stream, recovery
        self._stored = client.with_options(max_retries=0, timeout=recovery.call_timeout).responses

    async def __aenter__(self) -> "_AsyncStream":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self._stream.close()

    async def __aiter__(self) -> Any:
        received = Received()
        try:
            async for event in self._stream:
                received.note(event)
                yield event
            broken: Optional[Exception] = None if received.finished else _ended_early()
        except Exception as error:
            if not _broke_off(error):
                raise
            broken = error
        if broken and not received.finished:
            if not received.response_id:
                raise broken
            for event in received.missing(await self._fetch(received.response_id, broken)):
                yield event
        await self._forget(received.response_id)

    async def _fetch(self, response_id: str, broken: Exception) -> Any:
        log.warning("Connection lost mid-reply (%s); asking for the finished answer %s", broken, response_id)
        for pause in self._recovery.pauses():
            await self._recovery.async_sleep(pause)
            try:
                response = await self._stored.retrieve(response_id)
            except Exception as error:
                if not _worth_another_try(error):
                    raise broken from error
                continue
            if response.status in FINISHED:
                log.warning("Fetched the finished answer %s", response_id)
                return response
        raise broken

    async def _forget(self, response_id: Optional[str]) -> None:
        if not response_id:
            return
        try:
            await self._stored.delete(response_id)
        except Exception as error:
            log.warning("Could not delete the stored answer %s: %s", response_id, error)
