"""A streamed Anthropic call asks for the model's own output limit; one
without streaming for no more than the SDK allows it (llm/providers.AnthropicProvider)."""

from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from app.llm.providers import ANTHROPIC_MAX_TOKENS, AnthropicProvider


def _provider(limits):
    return AnthropicProvider(catalog=lambda: {m: SimpleNamespace(output_limit=n, capabilities={})
                                              for m, n in limits.items()})


def test_an_answer_may_use_the_models_own_output_limit(monkeypatch):
    """Answers stream. At the non-streamed cap, a model reasoning hard ran
    out before it wrote a word."""
    sent = {}
    llm = _provider({"claude-big": 128_000, "claude-small": 8_000})
    for name in ("claude-big", "claude-small"):
        model = llm.create(name, "test-key", effort="high")

        def create(self, payload):
            sent[payload["model"]] = payload["max_tokens"]
            raise ConnectionError("sent")

        monkeypatch.setattr(type(model), "_create", create)
        with pytest.raises(ConnectionError):
            next(model.stream("hi"))
        with pytest.raises(ConnectionError):
            next(llm.with_web_search(model).stream("hi"))
    assert sent == {"claude-big": 128_000, "claude-small": 8_000}


def test_a_call_without_streaming_stays_within_its_cap():
    provider = _provider({"claude-big": 128_000, "claude-small": 8_000})
    big = provider.create("claude-big", "test-key")
    payload = big._get_request_payload([HumanMessage(content="hi")])
    assert payload["max_tokens"] == ANTHROPIC_MAX_TOKENS
    assert provider.create("claude-small", "test-key").max_tokens == 8_000


def test_the_cap_stays_under_what_the_sdk_refuses_without_streaming():
    # anthropic._base_client: a non-streamed call expected to take over 10
    # minutes (3,600 s × max_tokens / 128,000) is refused.
    assert 3600 * ANTHROPIC_MAX_TOKENS / 128_000 <= 600


def test_a_model_the_catalog_doesnt_know_keeps_the_client_default():
    assert _provider({}).create("claude-unknown", "test-key").max_tokens == 4096
