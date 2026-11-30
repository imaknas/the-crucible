"""`crucible import-data`: copy an old installation's data into a fresh one."""

import json
import os
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from app.cli import app as cli_app
from app.core.storage import set_storage, reset_storage
from app.llm import use_model_factory
from app.llm.fake import ScriptedModelFactory
from app.services import arena
from app.services.data_import import import_data, source_of

KEYS = {k: "test-key" for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY")}


async def _old_installation(root):
    """A data folder with one conversation and an uploaded file."""
    root.mkdir(parents=True, exist_ok=True)
    token = set_storage(source_of(str(root)))
    try:
        with use_model_factory(ScriptedModelFactory(delay=0)), patch.dict(os.environ, KEYS):
            async with arena.open_graph() as g:
                await arena.collect(arena.run_arena(g, "Q?", "t-old", ["gpt-5.4"], {}))
        os.makedirs(root / "uploads" / "abc", exist_ok=True)
        (root / "uploads" / "abc" / "plan.md").write_text("the plan")
        (root / "chroma_db").mkdir(exist_ok=True)
        (root / "chroma_db" / "index.bin").write_text("x")
        (root / ".env").write_text("OPENAI_API_KEY=secret")
    finally:
        reset_storage(token)


@pytest.mark.asyncio
async def test_an_old_installations_data_comes_into_a_fresh_one(tmp_path):
    old, new = tmp_path / "old", tmp_path / "service-state"
    await _old_installation(old)
    copied = import_data(source_of(str(old)), source_of(str(new)))
    assert copied == {"database": {"threads": 1, "debates": 0}, "uploads": 1, "index": True}
    assert (new / "uploads" / "abc" / "plan.md").read_text() == "the plan"
    assert not (new / ".env").exists()
    token = set_storage(source_of(str(new)))
    try:
        async with arena.open_graph() as g:
            messages = await arena.thread_messages(g, "t-old")
    finally:
        reset_storage(token)
    assert [m["role"] for m in messages] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_importing_into_data_or_from_nothing_is_refused(tmp_path):
    old = tmp_path / "old"
    await _old_installation(old)
    with pytest.raises(ValueError, match="No The Crucible database"):
        import_data(source_of(str(tmp_path / "nowhere")), source_of(str(tmp_path / "new")))
    with pytest.raises(ValueError, match="already where"):
        import_data(source_of(str(old)), source_of(str(old)))
    used = tmp_path / "used"
    await _old_installation(used)
    with pytest.raises(ValueError, match="already has data"):
        import_data(source_of(str(old)), source_of(str(used)))


@pytest.mark.asyncio
async def test_the_command_imports_into_this_installations_folder(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    await _old_installation(old)
    token = set_storage(source_of(str(new)))
    try:
        result = CliRunner().invoke(cli_app, ["import-data", str(old), "--format", "json"])
    finally:
        reset_storage(token)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["database"]["threads"] == 1


@pytest.mark.asyncio
async def test_while_an_import_runs_this_installation_opens_no_graph(tmp_path):
    from app.services.data_import import marker_path

    new = source_of(str(tmp_path / "new"))
    os.makedirs(tmp_path / "new")
    open(marker_path(new), "w").close()
    token = set_storage(new)
    try:
        with pytest.raises(ValueError, match="being imported"):
            async with arena.open_graph():
                pass
    finally:
        reset_storage(token)
    # Nothing is left behind by an import: no marker, no staged copies.
    os.remove(marker_path(new))
    old = tmp_path / "old"
    await _old_installation(old)
    import_data(source_of(str(old)), new)
    assert sorted(os.listdir(tmp_path / "new")) == ["checkpoints.sqlite", "chroma_db", "uploads"]


def test_the_committed_sample_imports_with_what_brunna_expects(tmp_path):
    # tests/fixtures/import-sample (make_import_sample.py): brunna's import
    # check runs on it and compares these numbers.
    sample = os.path.join(os.path.dirname(__file__), "fixtures", "import-sample")
    copied = import_data(source_of(sample), source_of(str(tmp_path / "fresh")))
    assert copied == {"database": {"threads": 3, "debates": 1}, "uploads": 2, "index": True}
    assert not os.path.exists(os.path.join(sample, ".env"))
