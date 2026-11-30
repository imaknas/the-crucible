"""Build tests/fixtures/import-sample/: a small, made-up "old data folder"
laid out like a checkout's backend/ (checkpoints.sqlite, uploads/,
chroma_db/), for trying `crucible import-data` and brunna's
`brunna service import` on something real but harmless.

Everything in it is invented and written by the scripted models
(app/llm/fake.py): three conversations (an arena turn with a synthesis, a
two-turn chat, one with two uploaded files searched), one debate and a
vote. No real data, no .env. Indexing the uploads loads the local
embedding model (all-MiniLM-L6-v2), offline once it is cached.

    cd backend && HF_HUB_OFFLINE=1 uv run python tests/fixtures/make_import_sample.py
"""

import asyncio
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "import-sample"
sys.path.insert(0, str(HERE.parent.parent))

GPT, CLAUDE, GEMINI = "gpt-6.2-sol", "claude-sonnet-5-5", "gemini-4-neon"
FILES = {
    "launch-plan.md": "# Launch plan (made up)\n\n1. Ship the beta to ten testers on Monday.\n2. Collect feedback for a week.\n3. Fix the top three issues before the public launch.\n",
    "budget.csv": "item,cost_usd\nhosting,40\ndomain,12\ntesting devices,300\n",
}


async def build() -> None:
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "XAI_API_KEY"):
        os.environ[key] = "sample-not-a-key"
    from app.core.storage import Storage, set_storage
    from app.llm import use_model_factory
    from app.llm.fake import ScriptedModelFactory
    from app.services.caller import CONFIGURED, set_caller

    set_storage(Storage(db_path=str(OUT / "checkpoints.sqlite"), upload_dir=str(OUT / "uploads"),
                        chroma_dir=str(OUT / "chroma_db"), env_path=None))
    set_caller("import-sample", CONFIGURED)
    from app import mcp_server as m

    with use_model_factory(ScriptedModelFactory(delay=0)):
        arena = await m.invoke_arena(prompt="Should a small team write its own login system?", models=[GPT, CLAUDE],
                                     synthesizer=GEMINI)
        await m.vote_answers(arena["thread_id"], "best", turn=arena["turn_id"],
                             best=arena["answers"][0]["checkpoint_id"], task_type="general", reason="clearer")
        chat = await m.invoke_arena(prompt="Name three ways to keep a meeting short.", models=[GPT], synthesize=False)
        await m.invoke_arena(prompt="Which of those works best for a team of four?", models=[GPT], synthesize=False,
                             thread_id=chat["thread_id"])
        docs = await m.invoke_arena(prompt="What does a launch plan need?", models=[CLAUDE], synthesize=False)
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in FILES.items():
                (Path(tmp) / name).write_text(text)
                await m.upload_document(docs["thread_id"], str(Path(tmp) / name))
        await m.invoke_arena(prompt="What does the uploaded plan leave out?", models=[CLAUDE], synthesize=False,
                             thread_id=docs["thread_id"], use_rag=True)
        await m.run_debate(prompt="Tabs or spaces?", models=[GPT, CLAUDE], max_rounds=1, synthesizer=GEMINI)


def settle(db_path: Path) -> None:
    """One self-contained file: the write-ahead log folded in."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("VACUUM")
    conn.close()


if __name__ == "__main__":
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    asyncio.run(build())
    settle(OUT / "checkpoints.sqlite")
    for p in OUT.rglob("*"):
        if p.name.endswith(("-wal", "-shm")) or p.name == ".env":
            p.unlink()
    from app.services.data_import import _counts

    print(OUT, _counts(str(OUT / "checkpoints.sqlite")))
