"""Tests for graph.py and the model factory.

No real client is ever built: providers and models are injected fakes.
"""

import pytest
from unittest.mock import patch, MagicMock

from app.llm import CallableModelFactory, ProviderModelFactory


def _cfg(get_model, **configurable):
    """A node config that injects `get_model(model_id, toggles)` as the model factory."""
    return {"configurable": {"model_factory": CallableModelFactory(get_model), **configurable}}


class _RecordingProvider:
    """A ChatProvider strategy that records what it was asked to build."""

    def __init__(self):
        self.created = []
        self.keys = []
        self.searched = []

    def create(self, model_id, api_key=None):
        self.created.append(model_id)
        self.keys.append(api_key)
        return f"client:{model_id}"

    def with_web_search(self, llm):
        self.searched.append(llm)
        return f"search:{llm}"


def _factory(env=None):
    providers = {f: _RecordingProvider() for f in ("openai", "anthropic", "google")}
    return ProviderModelFactory(providers=providers, env=env or {}), providers


# ─── ProviderModelFactory ─────────────────────────────────────────


class TestProviderModelFactory:
    @pytest.mark.parametrize(
        "model_id, family, env_key",
        [
            ("gpt-5.2", "openai", "OPENAI_API_KEY"),
            ("claude-sonnet-4-6", "anthropic", "ANTHROPIC_API_KEY"),
            ("gemini-3-flash-preview", "google", "GOOGLE_API_KEY"),
        ],
    )
    def test_builds_through_the_family_strategy(self, model_id, family, env_key):
        factory, providers = _factory({env_key: "k"})
        assert factory.chat(model_id) == f"client:{model_id}"
        assert providers[family].created == [model_id]
        # The key the factory checked is the one the client gets.
        assert providers[family].keys == ["k"]
        assert all(not p.created for f, p in providers.items() if f != family)

    @pytest.mark.parametrize(
        "model_id, env_key",
        [("gpt-5.2", "OPENAI_API_KEY"), ("claude-sonnet-4-6", "ANTHROPIC_API_KEY"), ("gemini-3-flash-preview", "GOOGLE_API_KEY")],
    )
    def test_missing_key_raises(self, model_id, env_key):
        factory, _ = _factory({})
        with pytest.raises(ValueError, match=env_key):
            factory.chat(model_id)

    def test_unknown_model_not_in_whitelist(self):
        factory, _ = _factory({"OPENAI_API_KEY": "k"})
        with pytest.raises(ValueError, match="not supported in the whitelist"):
            factory.chat("totally-unknown-model")

    def test_normalizes_case_and_whitespace(self):
        factory, providers = _factory({"OPENAI_API_KEY": "k"})
        factory.chat("  GPT-5.2  ")
        assert providers["openai"].created == ["gpt-5.2"]

    def test_web_search_only_for_native_search_models(self):
        from app.registry import MODEL_REGISTRY

        searchable = next(m for m, c in MODEL_REGISTRY.items() if c.get("native_search") and c["family"] == "openai")
        plain = next((m for m, c in MODEL_REGISTRY.items() if not c.get("native_search") and c["family"] == "openai"), None)
        factory, providers = _factory({"OPENAI_API_KEY": "k"})
        assert factory.chat(searchable, {"use_web_search": True}).startswith("search:")
        assert not factory.chat(searchable, {}).startswith("search:")
        if plain:
            assert not factory.chat(plain, {"use_web_search": True}).startswith("search:")


# ─── sanitize_messages() ──────────────────────────────────────────


class TestSanitizeMessages:
    """Tests for the robust message sanitization logic."""

    def test_empty_messages(self):
        from app.services.graph import sanitize_messages

        res = sanitize_messages([])
        assert len(res) == 1
        assert res[0].type == "human"

    def test_strip_empty_content(self):
        from app.services.graph import sanitize_messages
        from langchain_core.messages import HumanMessage, AIMessage, SystemMessage

        messages = [
            SystemMessage(content=""),  # Should get fallback "System Instruction"
            HumanMessage(content="\x00"),  # null byte, becomes empty and gets dropped
            AIMessage(content="Hello"),
        ]
        res = sanitize_messages(messages)
        # Sys Instruction + Human(Continue.) + AI(Hello)
        assert len(res) == 3
        assert res[0].type == "system"
        assert res[0].content == "System Instruction"
        assert res[1].type == "human"  # inserted because first non-sys must be human
        assert res[1].content == "Continue."
        assert res[2].type == "ai"
        assert res[2].content == "Hello"

    def test_merge_consecutive_roles(self):
        from app.services.graph import sanitize_messages
        from langchain_core.messages import HumanMessage, AIMessage, SystemMessage

        messages = [
            SystemMessage(content="Sys 1"),
            SystemMessage(content="Sys 2"),
            HumanMessage(content="H1"),
            HumanMessage(content="H2"),
            AIMessage(content="A1"),
            AIMessage(content="A2"),
        ]
        res = sanitize_messages(messages)
        # Sys messages are NOT merged in the final output in graph.py currently, only user/ai pairs.
        assert len(res) == 4
        assert res[0].type == "system" and "Sys 1" in res[0].content
        assert res[1].type == "system" and "Sys 2" in res[1].content
        assert res[2].type == "human" and "H1\n\n---\n\nH2" in res[2].content
        assert res[3].type == "ai" and "A1\n\n---\n\nA2" in res[3].content

    def test_prune_history_keeps_the_verbatim_window(self):
        """The messages just before a summary were left out of it, so they stay
        visible on every later turn; older ones are covered by the summary."""
        from app.services.graph import KEEP_VERBATIM, sanitize_messages
        from langchain_core.messages import HumanMessage, AIMessage, SystemMessage

        old = [
            (HumanMessage if i % 2 == 0 else AIMessage)(content=f"Old {i}")
            for i in range(10)
        ]
        messages = [
            SystemMessage(content="Base Rule"),
            *old,
            SystemMessage(content="PREVIOUS CONTEXT SUMMARY: We talked about X"),
            AIMessage(content="Reply after summary"),
            HumanMessage(content="New question"),
        ]
        res = sanitize_messages(messages)
        # Consecutive same-role messages get merged for strict alternation, so
        # match on content within the joined transcript.
        transcript = "\n".join(m.content for m in res)
        assert res[0].content == "Base Rule"
        kept = [f"Old {i}" for i in range(10 - KEEP_VERBATIM, 10)]
        dropped = [f"Old {i}" for i in range(10 - KEEP_VERBATIM)]
        assert all(k in transcript for k in kept)
        assert not any(f"{d}\n" in transcript + "\n" or transcript.endswith(d) for d in dropped)
        # Chronological: summary, then the verbatim window, then newer turns.
        positions = [transcript.index(x) for x in ["PREVIOUS CONTEXT SUMMARY", *kept, "Reply after summary", "New question"]]
        assert positions == sorted(positions)


# ─── Token Limits ────────────────────────────────────────────────


class TestTokenUtils:
    def test_get_token_limit(self):
        from app.services.graph import get_token_limit

        assert get_token_limit("gpt-5.2") >= 60000
        assert get_token_limit("claude-sonnet-4-6") >= 20000
        assert get_token_limit("unknown-model") == 60_000

    def test_count_tokens(self):
        from app.services.graph import count_tokens
        from langchain_core.messages import HumanMessage

        messages = [HumanMessage(content="Hello world!")]
        assert count_tokens(messages) > 0
        assert count_tokens([]) == 0

    def test_count_tokens_reads_a_special_token_as_text(self):
        # An answer quoting "<|endoftext|>" used to fail the turn reading it.
        from app.services.graph import count_tokens
        from langchain_core.messages import AIMessage

        assert count_tokens([AIMessage(content="GPT-2 ends documents with <|endoftext|>.")]) > 0


# ─── LangGraph Nodes ────────────────────────────────────────────────


class TestNodes:
    def test_drafting_node(self):
        mock_get_model = MagicMock()
        from app.services.graph import drafting_node
        from langchain_core.messages import AIMessage, HumanMessage

        mock_llm = MagicMock()
        mock_response = AIMessage(content="This is a test. There is a contradiction here.")
        mock_llm.invoke.return_value = mock_response
        mock_get_model.return_value = mock_llm

        state = {
            "active_peer": "gpt-5.2",
            "toggles": {},
            "messages": [HumanMessage(content="Hello")],
            "is_deliberation": False,
            "retrieved_chunks": [{"filename": "doc.pdf", "text": "Some facts."}],
        }

        res = drafting_node(state, config=_cfg(mock_get_model, thread_id="test"))

        mock_get_model.assert_called_once_with("gpt-5.2", state["toggles"])
        mock_llm.invoke.assert_called_once()
        (sent,) = mock_llm.invoke.call_args.args
        assert [m.type for m in sent] == ["human"]  # search results are not a system prompt
        question, notes = sent[-1].content
        assert question["text"] == "Hello" and "Some facts." in notes["text"]

        out_msg = res["messages"][0]
        assert "This is a test" in out_msg.content
        assert out_msg.name == "gpt-5.2"
        assert out_msg.additional_kwargs["model_id"] == "gpt-5.2"
        # No self-reported confidence and no keyword "conflict" flag any more.
        assert "confidence" not in out_msg.additional_kwargs
        assert "conflict" not in out_msg.additional_kwargs

    @staticmethod
    def _sent(state, **configurable):
        from app.services.graph import drafting_node
        from langchain_core.messages import AIMessage

        mock_llm = MagicMock()
        mock_llm.invoke.return_value = AIMessage(content="ok")
        res = drafting_node(state, config=_cfg(lambda *_: mock_llm, thread_id="test", **configurable))
        return mock_llm.invoke.call_args.args[0], res

    def test_search_results_leave_the_cached_prefix_alone(self):
        """Results differ every turn: in the system prompt they made every
        turn re-read the whole history at full price."""
        from langchain_core.messages import AIMessage, HumanMessage

        history = [HumanMessage(content="q0"), AIMessage(content="a0"), HumanMessage(content="q1")]
        sent = []
        for text in ("First result.", "Second result."):
            messages, _ = self._sent({"active_peer": "gpt-5.4", "toggles": {}, "messages": history,
                                      "retrieved_chunks": [{"filename": "doc.pdf", "text": text}]},
                                     system_prompt="Be brief.")
            sent.append(messages)
        first, second = sent
        assert [m.content for m in first[:-1]] == [m.content for m in second[:-1]]
        assert first[0].type == "system" and "result" not in first[0].content
        question, notes = first[-1].content
        assert question["text"] == "q1" and "First result." in notes["text"] and "[1]" in notes["text"]

    def test_drafting_node_sends_no_system_message_by_default(self):
        """Models answer as they ship: no persona, no confidence instruction."""
        from langchain_core.messages import HumanMessage

        sent, _ = self._sent({"active_peer": "gpt-5.4", "toggles": {}, "messages": [HumanMessage(content="Hello")]})
        assert [m.type for m in sent] == ["human"]
        assert sent[0].content[0]["text"] == "Hello"  # the time note follows as its own block
        text = "\n".join(str(m.content) for m in sent)
        assert "metadata" not in text.lower() and "confidence" not in text.lower()

    def test_a_custom_system_prompt_is_the_whole_system_message(self):
        from app.services.graph import SYSTEM_PROMPT_CONFIG_KEY
        from langchain_core.messages import HumanMessage

        state = {"active_peer": "gpt-5.4", "toggles": {}, "messages": [HumanMessage(content="Hello")]}
        sent, _ = self._sent(state, **{SYSTEM_PROMPT_CONFIG_KEY: "Answer in French."})
        assert [m.type for m in sent] == ["system", "human"]
        assert sent[0].content == "Answer in French."

    def test_deliberation_puts_the_custom_prompt_before_the_critic_role(self):
        from app.services.graph import SYSTEM_PROMPT_CONFIG_KEY
        from langchain_core.messages import HumanMessage

        state = {
            "active_peer": "claude-sonnet-4-6",
            "toggles": {},
            "messages": [HumanMessage(content="Hello")],
            "is_deliberation": True,
        }
        sent, res = self._sent(state, **{SYSTEM_PROMPT_CONFIG_KEY: "Answer in French."})
        system = sent[0].content
        assert sent[0].type == "system"
        assert system.index("Answer in French.") < system.index("critical reviewer")
        assert res["is_deliberation"] is False

        # Without a custom prompt the critic role is still sent on its own.
        sent, _ = self._sent(dict(state))
        assert sent[0].type == "system" and sent[0].content.startswith("You are 'claude-sonnet-4-6', a critical reviewer")

    def test_synthesis_node_is_a_pass_through(self):
        """It used to call the turn's model on every turn to rewrite a thesis
        nothing displayed; it is kept only so old checkpoints replay."""
        mock_get_model = MagicMock()
        from app.services.graph import synthesis_node, workflow
        from langchain_core.messages import HumanMessage

        state = {
            "active_peer": "gpt-5.2",
            "toggles": {"use_web_search": True},
            "messages": [HumanMessage(content="This is a long enough message to have triggered synthesis.")],
            "current_thesis": "Old thesis.",
        }
        assert synthesis_node(state, _cfg(mock_get_model)) == {}
        mock_get_model.assert_not_called()
        assert "synthesis" in workflow.nodes

    def test_a_turn_that_writes_a_summary_still_searches(self):
        """The summary is appended after the question on the turn it is
        written; retrieval used to see it last and search nothing."""
        from app.core.schema import summary_message
        from app.services.graph import retrieve_node
        from langchain_core.messages import HumanMessage

        doc = MagicMock(page_content="Fact", metadata={"filename": "f.txt"})
        asked = []
        state = {"toggles": {"use_rag": True},
                 "messages": [HumanMessage(content="Query"), summary_message("earlier talk")]}
        res = retrieve_node(state, {"configurable": {"thread_id": "t",
                                                     "retriever": lambda q, t: asked.append(q) or [doc]}})
        assert asked == ["Query"] and [c["text"] for c in res["retrieved_chunks"]] == ["Fact"]

    @patch("app.services.graph.rag_service.retrieve_context")
    def test_retrieve_node(self, mock_retrieve):
        from app.services.graph import retrieve_node
        from langchain_core.messages import HumanMessage

        # RAG disabled
        assert retrieve_node({"toggles": {"use_rag": False}}, {}) == {
            "retrieved_chunks": []
        }

        # RAG enabled, no query
        assert retrieve_node({"toggles": {"use_rag": True}, "messages": []}, {}) == {
            "retrieved_chunks": []
        }

        # RAG enabled, query
        mock_doc = MagicMock()
        mock_doc.page_content = "Fact"
        mock_doc.metadata = {"filename": "test.pdf"}
        mock_retrieve.return_value = [mock_doc]

        state = {
            "toggles": {"use_rag": True},
            "messages": [HumanMessage(content="Query")],
        }
        res = retrieve_node(state, {"configurable": {"thread_id": "test"}})
        assert len(res["retrieved_chunks"]) == 1
        assert res["retrieved_chunks"][0]["text"] == "Fact"
        mock_retrieve.assert_called_once_with("Query", "test")

    @pytest.mark.asyncio
    async def test_grade_retrieval_node(self):
        mock_get_model = MagicMock()
        from app.services.graph import grade_retrieval_node
        from langchain_core.messages import AIMessage, HumanMessage

        mock_llm = MagicMock()
        mock_get_model.return_value = mock_llm

        async def mock_ainvoke(*args, **kwargs):
            content = args[0][0].content
            if "Fact 1" in content:
                return AIMessage(content="yes")
            return AIMessage(content="no")

        mock_llm.ainvoke = mock_ainvoke

        state = {
            "retrieved_chunks": [
                {"text": "Fact 1", "filename": "test1"},
                {"text": "Fact 2", "filename": "test2"},
            ],
            "messages": [HumanMessage(content="Query")],
            "active_peer": "gpt-5.2",
        }

        res = await grade_retrieval_node(state, _cfg(mock_get_model))
        assert len(res["retrieved_chunks"]) == 1
        assert res["retrieved_chunks"][0]["text"] == "Fact 1"

    def test_summarize_history(self):
        mock_get_model = MagicMock()
        from app.services.graph import summarize_history
        from langchain_core.messages import HumanMessage, AIMessage

        mock_llm = MagicMock()
        mock_llm.invoke.return_value = AIMessage(content="Summarized.")
        mock_get_model.return_value = mock_llm

        messages = [HumanMessage(content=f"M{i}") for i in range(10)]
        state = {"messages": messages, "active_peer": "gpt-5.2"}

        with patch("app.services.graph.count_tokens", return_value=100000):
            with patch("app.services.graph.get_token_limit", return_value=10):
                res = summarize_history(state, _cfg(mock_get_model))

        assert len(res["messages"]) == 1
        assert "PREVIOUS CONTEXT SUMMARY:" in res["messages"][0].content


class _GraderSpy:
    """Records which model grades, with which toggles and call tags."""

    def __init__(self):
        self.built = []
        self.tags = []

    def __call__(self, model_id, toggles):
        self.built.append((model_id, dict(toggles or {})))
        spy = self

        class _Model:
            async def ainvoke(self, messages, config=None):
                from langchain_core.messages import AIMessage

                spy.tags.append(list((config or {}).get("tags") or []))
                return AIMessage(content="yes")

        return _Model()


def _grading_state(peer="claude-sonnet-5"):
    from langchain_core.messages import HumanMessage

    return {
        "retrieved_chunks": [{"text": "Fact 1", "filename": "a"}, {"text": "Fact 2", "filename": "b"}],
        "messages": [HumanMessage(content="Query")],
        "active_peer": peer,
        "toggles": {"use_rag": True, "use_web_search": True},
    }


@pytest.mark.asyncio
async def test_grading_uses_the_default_small_model_without_tools(monkeypatch):
    from app.registry import GRADER_MODELS
    from app.services.graph import grade_retrieval_node
    from app.services.recall import INTERNAL_TAG

    monkeypatch.setenv("OPENAI_API_KEY", "k")
    spy = _GraderSpy()
    await grade_retrieval_node(_grading_state(), _cfg(spy))
    expected = next(m for m in GRADER_MODELS if m.startswith("gpt"))
    assert spy.built == [(expected, {})]
    assert spy.tags == [[INTERNAL_TAG], [INTERNAL_TAG]]


@pytest.mark.asyncio
async def test_a_run_can_name_the_grader():
    from app.services.graph import GRADER_CONFIG_KEY, grade_retrieval_node

    spy = _GraderSpy()
    await grade_retrieval_node(_grading_state(), _cfg(spy, **{GRADER_CONFIG_KEY: "gemini-3.8-flash"}))
    assert spy.built == [("gemini-3.8-flash", {})]


@pytest.mark.asyncio
async def test_without_any_grader_key_the_answering_model_grades_without_tools(monkeypatch):
    from app.services.graph import grade_retrieval_node

    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    spy = _GraderSpy()
    await grade_retrieval_node(_grading_state("claude-sonnet-5"), _cfg(spy))
    assert spy.built == [("claude-sonnet-5", {})]
