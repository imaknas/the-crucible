"""Gemini answers written in the background at Google and streamed from there.

On the Interactions API a background answer belongs to Google's server, not
to the connection that asked for it. Two things follow that generateContent
can't do:

- It may run past 65,536 output tokens ("long decode"). Reasoning counts
  toward that limit, and Gemini 4 Carbon at high effort could spend all of it
  before writing a word, billed all the same.
- A stream that breaks off can be taken up again after the last event that
  arrived, so a lost connection loses nothing (OpenAI and xAI: recovery.py).

langchain-google-genai streams an interaction but polls a background one, and
gives up when a stream breaks. ``BackgroundInteractions`` stands in for the
SDK's interactions resource under it: a streamed call is made as a background
one, and its events arrive as one unbroken stream.

The first word comes two to four seconds later than from generateContent, and
the text in pieces about a second apart (measured 2026-12-26), so only answers
worth a long think are made this way (providers.BACKGROUND_EFFORTS). Google has to store a background answer; it is deleted
once it has arrived, and one nobody reads to its end is cancelled, since it
would go on being written and billed."""

import logging
import threading
import weakref
from typing import Any, Iterator, Optional

from app.llm.recovery import DEFAULT_RECOVERY, Recovery

log = logging.getLogger(__name__)

class BackgroundInteractions:
    """An SDK interactions resource whose streamed calls run in the
    background. Everything else is the resource's own. ``model`` is the chat
    model it belongs to, which closes the connections when it goes away."""

    def __init__(self, interactions: Any, model: Any, recovery: Recovery = DEFAULT_RECOVERY):
        self._wrapped, self._recovery = interactions, recovery
        self._model = weakref.ref(model)  # the model holds this resource

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)

    def create(self, **request: Any) -> Any:
        if not request.get("stream"):
            return self._wrapped.create(**request)
        request.pop("automatic_continuation", None)  # Google continues a background answer itself
        opened = self._wrapped.create(**{**request, "background": True, "store": True})
        same = {k: request[k] for k in ("timeout", "api_version", "extra_headers") if k in request}
        return BackgroundStream(opened, self._wrapped, self._recovery, same, keep=self._model())


class _Arrived:
    """How far the answer has come."""

    def __init__(self) -> None:
        self.interaction_id: Optional[str] = None
        self.event_id: Optional[str] = None
        self.finished = False
        # What came after the last event with an id: a stream taken up from
        # that id sends these again.
        self._since: list[tuple[str, Any]] = []
        self._again: list[tuple[str, Any]] = []

    def resuming(self) -> None:
        self._again = list(self._since)

    def is_new(self, event: Any) -> bool:
        """Note an event; False for one that already arrived."""
        kind = event.event_type
        mark = (kind, getattr(event, "index", None))
        if self._again:
            if mark == self._again[0]:
                self._again.pop(0)
                return False
            self._again = []
        if kind == "interaction.created":
            if self.interaction_id:
                return False
            self.interaction_id = event.interaction.id
        if kind in ("interaction.completed", "error") or _status(event) in ("failed", "cancelled"):
            self.finished = True  # what follows "completed" is the usage, so only its own event ends it
        if event_id := getattr(event, "event_id", None):
            self.event_id, self._since = event_id, []
        else:
            self._since.append(mark)
        return True


def _status(event: Any) -> Optional[str]:
    return getattr(event, "status", None) or getattr(getattr(event, "interaction", None), "status", None)


def _broke_off(error: Exception) -> bool:
    """A connection lost while reading, as the HTTP library or the SDK puts it."""
    import httpx
    import httpx2
    from google.genai._interactions_errors import APIConnectionError

    return isinstance(error, (httpx.TransportError, httpx2.TransportError, APIConnectionError, OSError))


class BackgroundStream:
    """The events of one background answer, taken up again when the
    connection breaks. ``same``: request settings each new stream needs too.
    ``keep`` stays alive until the stored answer is gone: the model, or its
    connections would close before that.
    It gives up once ``recovery.wait`` passes without a new event."""

    def __init__(self, stream: Any, interactions: Any, recovery: Recovery, same: Optional[dict] = None,
                 keep: Any = None):
        self._keep = keep
        self._stream, self._interactions, self._recovery, self._same = stream, interactions, recovery, same or {}
        self._pauses: Optional[Iterator[float]] = None
        self._arrived = _Arrived()
        self._events = self._read()

    def __iter__(self) -> Iterator[Any]:
        return self._events

    def close(self) -> None:
        self._events.close()
        self._stream.close()

    def _read(self) -> Iterator[Any]:
        arrived = self._arrived
        try:
            while not arrived.finished:
                broken: Exception = ConnectionError("The connection closed before the reply was complete.")
                try:
                    for event in self._stream:
                        if arrived.is_new(event):
                            self._pauses = None
                            yield event
                except Exception as error:
                    if not _broke_off(error):
                        raise
                    broken = error
                if not arrived.finished:
                    self._stream = self._take_up_again(broken)
        finally:
            # On a thread of its own: it takes about a second, and the caller is done.
            threading.Thread(target=self._forget, name="forget-reply").start()

    def _take_up_again(self, broken: Exception) -> Any:
        answer = self._arrived.interaction_id
        if not answer:
            raise broken
        log.warning("Connection lost mid-reply (%s); taking up %s again", broken, answer)
        self._pauses = self._pauses or self._recovery.pauses()
        for pause in self._pauses:
            self._recovery.sleep(pause)
            try:
                stream = self._interactions.get(id=answer, stream=True, last_event_id=self._arrived.event_id,
                                                **self._same)
            except Exception as error:
                if not _worth_another_try(error):
                    raise broken from error
                continue
            self._arrived.resuming()
            log.warning("Took up %s again", answer)
            return stream
        raise broken

    def _forget(self) -> None:
        answer = self._arrived.interaction_id
        if not answer:
            return
        steps = [self._interactions.delete] if self._arrived.finished else [self._interactions.cancel, self._interactions.delete]
        for step in steps:
            try:
                step(id=answer)
            except Exception as error:
                log.warning("Could not %s the stored answer %s: %s", step.__name__, answer, error)


def _worth_another_try(error: Exception) -> bool:
    """Still no connection, or a passing refusal; a wrong key and the like are not."""
    # The SDK's errors carry the HTTP status.
    status = getattr(error, "status_code", None)
    return _broke_off(error) or status in (404, 408, 409, 429) or (isinstance(status, int) and status >= 500)
