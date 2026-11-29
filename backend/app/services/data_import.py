"""Bring a copy of The Crucible's data from one place into another:
someone who used it on their own and then installed it as a brunna
service, whose data starts empty in the service's own folder.

What is copied is what a run keeps (brunna-service.yaml `data`): the
database (conversations, debates, votes, reviews, checks, saved cases),
the uploaded files and the search index. Never a `.env`: keys belong to
where they are set. Only into an empty destination: merging two
databases would mix two histories' checkpoints, so it is refused.
"""

import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Dict

from app.core.storage import Storage

DATABASE = "checkpoints.sqlite"
UPLOADS = "uploads"
INDEX = "chroma_db"


def source_of(folder: str) -> Storage:
    """The locations inside an old data folder: a checkout's `backend/`, or
    another service's state folder (same layout)."""
    root = Path(folder).expanduser()
    return Storage(db_path=str(root / DATABASE), upload_dir=str(root / UPLOADS),
                   chroma_dir=str(root / INDEX), env_path=None)


def _has_data(db_path: str) -> bool:
    if not os.path.exists(db_path):
        return False
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return any(conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone()
                   for t in ("checkpoints", "thread_metadata", "debate_sessions", "saved_cases") if t in tables)
    finally:
        conn.close()


def _nonempty_dir(path: str) -> bool:
    return os.path.isdir(path) and any(os.scandir(path))


def import_data(source: Storage, dest: Storage) -> Dict[str, Any]:
    """Copy ``source``'s data into ``dest``; returns what was copied:
    {database: {threads, debates}, uploads: files, index: bool}.
    ValueError when the source has no database or the destination already
    has data. The database is copied with SQLite's backup API, so a server
    that has it open (WAL mode) still yields a consistent copy."""
    if not os.path.exists(source.db_path):
        raise ValueError(f"No The Crucible database at {source.db_path}.")
    if os.path.realpath(source.db_path) == os.path.realpath(dest.db_path):
        raise ValueError("That is already where the data is.")
    if _has_data(dest.db_path) or _nonempty_dir(dest.upload_dir) or _nonempty_dir(dest.chroma_dir):
        raise ValueError(
            f"The destination already has data ({os.path.dirname(dest.db_path)}): importing would mix two "
            "histories. Import into a fresh installation, before using it."
        )
    os.makedirs(os.path.dirname(dest.db_path) or ".", exist_ok=True)
    src = sqlite3.connect(f"file:{source.db_path}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(dest.db_path)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    copied = {"database": _counts(dest.db_path), "uploads": 0, "index": False}
    if os.path.isdir(source.upload_dir):
        shutil.copytree(source.upload_dir, dest.upload_dir, dirs_exist_ok=True)
        copied["uploads"] = sum(len(files) for _, _, files in os.walk(dest.upload_dir))
    if os.path.isdir(source.chroma_dir):
        shutil.copytree(source.chroma_dir, dest.chroma_dir, dirs_exist_ok=True)
        copied["index"] = True
    return copied


def _counts(db_path: str) -> Dict[str, int]:
    conn = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        threads = conn.execute(
            "SELECT COUNT(DISTINCT thread_id) FROM checkpoints WHERE instr(thread_id, '::') = 0").fetchone()[0] \
            if "checkpoints" in tables else 0
        debates = conn.execute("SELECT COUNT(*) FROM debate_sessions").fetchone()[0] if "debate_sessions" in tables else 0
        return {"threads": threads, "debates": debates}
    finally:
        conn.close()
