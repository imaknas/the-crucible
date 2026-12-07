"""A key changed in backend/.env reaches a process that is already running
(core/keyfile.py): on 2026-12-08 every MCP server kept calling with keys the
providers had revoked until it was restarted."""

import os

from app.core.keyfile import KeyFile
from app.llm.factory import KeyRefreshing, ProviderModelFactory

NAMES = ["OPENAI_API_KEY", "XAI_API_KEY", "GOOGLE_API_KEY"]


def _write(path, text):
    # A new size or modification time is how a change is noticed.
    path.write_text(text)
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


def test_a_changed_key_is_read_again_and_the_real_environment_still_wins(tmp_path):
    env_file = tmp_path / ".env"
    _write(env_file, 'OPENAI_API_KEY="old-openai"\nXAI_API_KEY=old-xai\nHOST=0.0.0.0\n')
    environ = {"XAI_API_KEY": "from-the-platform"}
    keys = KeyFile(str(env_file), NAMES, environ)
    keys.load()
    # As load_dotenv: the file fills what the environment lacks.
    assert environ == {"OPENAI_API_KEY": "old-openai", "XAI_API_KEY": "from-the-platform", "HOST": "0.0.0.0"}
    assert keys.refresh() is False  # unchanged: not read again

    _write(env_file, 'OPENAI_API_KEY="new-openai"\nXAI_API_KEY=new-xai\nGOOGLE_API_KEY=new-google\nHOST=::\n')
    assert keys.refresh() is True
    assert environ["OPENAI_API_KEY"] == "new-openai"
    assert environ["GOOGLE_API_KEY"] == "new-google"  # added to the file later
    assert environ["XAI_API_KEY"] == "from-the-platform"  # set outside the file: never touched
    assert environ["HOST"] == "0.0.0.0"  # only keys follow the file

    _write(env_file, "GOOGLE_API_KEY=new-google\n")
    keys.refresh()
    assert "OPENAI_API_KEY" not in environ  # removed from the file, removed here

    env_file.unlink()
    keys.refresh()
    assert "GOOGLE_API_KEY" not in environ and environ["XAI_API_KEY"] == "from-the-platform"


def test_without_a_file_nothing_is_loaded(tmp_path):
    environ = {}
    keys = KeyFile(str(tmp_path / ".env"), NAMES, environ)
    keys.load()
    assert environ == {} and keys.refresh() is False


class _Provider:
    def __init__(self):
        self.keys = []

    def create(self, model_id, api_key=None, effort=None):
        self.keys.append(api_key)
        return object()

    def with_web_search(self, llm):
        return llm


def test_the_next_model_is_built_with_the_key_the_file_holds_now(tmp_path):
    env_file = tmp_path / ".env"
    _write(env_file, "OPENAI_API_KEY=revoked\n")
    environ = {}
    keys = KeyFile(str(env_file), NAMES, environ)
    keys.load()
    provider = _Provider()
    factory = KeyRefreshing(ProviderModelFactory(providers={"openai": provider}, env=environ), keys.refresh)

    factory.chat("gpt-6.2-sol")
    _write(env_file, "OPENAI_API_KEY=rotated\n")
    factory.chat("gpt-6.2-sol")
    assert provider.keys == ["revoked", "rotated"]


def test_every_mcp_tool_call_brings_the_keys_up_to_date(monkeypatch):
    from app import mcp_server

    calls = []

    class Keys:
        def refresh(self):
            calls.append(1)

    monkeypatch.setattr(mcp_server, "KEYS", Keys())
    list_models = getattr(mcp_server.list_models, "fn", mcp_server.list_models)
    list_models()
    assert calls == [1]
