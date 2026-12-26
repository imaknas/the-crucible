"""Where the app stores things is chosen by the entry point (core/storage.py)."""

import os
import asyncio
import contextvars

import pytest
from fastapi.testclient import TestClient

from app.core import database as db
from app.core.storage import current_storage, env_file, MissingData, NoStorage, reset_storage, set_storage, Storage


def test_two_storages_in_one_process_stay_apart(tmp_path):
    a = Storage.from_env({}).under(str(tmp_path / "a"))
    b = Storage.from_env({}).under(str(tmp_path / "b"))
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    async def title(storage, name):
        set_storage(storage)  # this task's own context
        await asyncio.to_thread(db.init_db)
        await asyncio.to_thread(db.rename_thread, "t", name)
        return await asyncio.to_thread(db.get_thread_title, "t")

    async def both():
        return await asyncio.gather(title(a, "in a"), title(b, "in b"))

    assert asyncio.run(both()) == ["in a", "in b"]
    token = set_storage(a)
    try:
        assert db.get_thread_title("t") == "in a"
    finally:
        reset_storage(token)


def test_a_run_given_no_storage_fails_instead_of_using_the_apps():
    def outside():
        set_storage(None)  # a context nobody chose a storage for
        with pytest.raises(NoStorage, match="No storage was set"):
            current_storage()
        with pytest.raises(NoStorage):
            db.get_db_connection()

    contextvars.copy_context().run(outside)


def test_the_server_uses_the_storage_it_was_built_with(tmp_path):
    from app.main import create_app

    storage = Storage.from_env({}).under(str(tmp_path))
    app = create_app(storage=storage)
    with TestClient(app) as client:
        assert client.get("/threads").json() == {"threads": []}
    assert (tmp_path / "checkpoints.sqlite").exists()


def test_the_model_listing_carries_dated_prices():
    from app.services.arena import list_models

    luna = next(m for m in list_models(day="2026-10-31") if m["id"] == "gpt-6-luna")
    assert luna["price_per_mtok"]["input"] > 0 and luna["price_per_mtok"]["output"] > 0
    assert luna["context_window"]


def test_a_brunna_service_keeps_everything_in_its_state_folder_and_has_no_env_file(tmp_path):
    from app.core.storage import SERVICE_STATE_VAR, Storage, env_file

    state = str(tmp_path / "state")
    s = Storage.from_env({SERVICE_STATE_VAR: state})
    assert s.db_path == f"{state}/checkpoints.sqlite"
    assert s.upload_dir == f"{state}/uploads"
    assert s.chroma_dir == f"{state}/chroma_db"
    assert s.env_path is None and env_file({SERVICE_STATE_VAR: state}) is None
    # An explicit location still wins.
    assert Storage.from_env({SERVICE_STATE_VAR: state, "DATABASE_PATH": "/elsewhere.sqlite"}).db_path == "/elsewhere.sqlite"
    # Outside a service: backend/ and backend/.env, as before.
    plain = Storage.from_env({})
    assert plain.db_path.endswith("backend/checkpoints.sqlite") and plain.env_path.endswith("backend/.env")


# ─── Run from a prepared copy of a version ───────────────────────


def test_a_copy_finds_what_git_lacks_in_the_live_folder(tmp_path):
    backend = tmp_path / "project" / "backend"
    backend.mkdir(parents=True)
    env = {"BRUNNA_SERVICE_FOLDER": str(tmp_path / "project")}
    with pytest.raises(MissingData, match=r"\.env is missing"):
        env_file(env)
    (backend / ".env").write_text("OPENAI_API_KEY=k\n")
    with pytest.raises(MissingData, match="checkpoints.sqlite is missing"):
        Storage.from_env(env)
    assert not (backend / "checkpoints.sqlite").exists()
    (backend / "checkpoints.sqlite").touch()
    assert Storage.from_env(env) == Storage(
        db_path=str(backend / "checkpoints.sqlite"), upload_dir=str(backend / "uploads"),
        chroma_dir=str(backend / "chroma_db"), env_path=str(backend / ".env"))


def test_without_a_live_folder_the_app_uses_its_own_and_starts_empty():
    storage = Storage.from_env({})
    assert storage.env_path == env_file({}) and storage.env_path.endswith("/backend/.env")
    assert os.path.dirname(storage.db_path) == os.path.dirname(storage.env_path)


def test_an_installed_service_keeps_to_its_state_folder(tmp_path):
    env = {"BRUNNA_SERVICE_STATE": str(tmp_path), "BRUNNA_SERVICE_FOLDER": "/elsewhere"}
    storage = Storage.from_env(env)
    assert storage.env_path is None and storage.db_path == str(tmp_path / "checkpoints.sqlite")
