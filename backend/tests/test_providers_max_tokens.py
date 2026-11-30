"""Anthropic requests ask for the model's own output limit, within what a
non-streamed call may ask for (llm/providers.AnthropicProvider)."""

from types import SimpleNamespace

from langchain_core.messages import HumanMessage

from app.llm.providers import ANTHROPIC_MAX_TOKENS, AnthropicProvider


def _provider(limits):
    return AnthropicProvider(catalog=lambda: {m: SimpleNamespace(output_limit=n, capabilities={})
                                              for m, n in limits.items()})


def test_a_reply_may_use_the_models_own_output_limit_within_the_non_streamed_cap():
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
