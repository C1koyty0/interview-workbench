"""Store source materials in SQLite, apply manual edits on read, and replace batches atomically."""

import sqlite3
from contextlib import closing
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.knowledge.pdf import Material


def _query(path: Path, *, details: bool, ids: list[str] | None = None) -> list[dict]:
    if ids == []:
        return []
    sql = """SELECT p.id, coalesce(e.name,p.name) AS name,
             coalesce(e.domain,p.domain) AS domain, coalesce(e.summary,p.summary) AS summary"""
    if details:
        sql += ", content, source, page_start, page_end"
    sql += " FROM points p LEFT JOIN edits e USING(id) WHERE coalesce(e.hidden,0)=0"
    if ids is not None:
        sql += " AND p.id IN (" + ",".join("?" for _ in ids) + ")"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute(sql + " ORDER BY p.rowid", ids or [])]
    if ids is None:
        return rows
    found = {row["id"]: row for row in rows}
    return [found[key] for key in dict.fromkeys(ids) if key in found]


def catalog(path: Path) -> list[dict]:
    return _query(path, details=False)


def read(path: Path, ids: list[str] | None = None) -> list[dict]:
    """Omit IDs to fetch all visible materials and their sources in one query."""
    return _query(path, details=True, ids=ids)


class ImportConflict(ValueError):
    """Reject unsafe replacement while holding the database write lock."""


class ReplaceRequired(ImportConflict):
    """Require explicit confirmation before replacing existing materials."""


def replace_all(database: Path, rows: list["Material"], *, allow_replace: bool = True, validate: Callable[[list[dict]], None] | None = None) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS points(
            id TEXT PRIMARY KEY, name TEXT, domain TEXT, summary TEXT, content TEXT,
            source TEXT, page_start INTEGER, page_end INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS edits(
            id TEXT PRIMARY KEY, name TEXT, domain TEXT, summary TEXT, hidden INTEGER)""")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_jobs'").fetchone():
            if db.execute("SELECT 1 FROM knowledge_jobs WHERE state='running' LIMIT 1").fetchone():
                raise ImportConflict("已有加工批次正在运行，请等待批次结束后导入")
        if not allow_replace and db.execute("SELECT 1 FROM points LIMIT 1").fetchone():
            raise ReplaceRequired("知识库已有材料，请显式设置 replace=true 确认全量替换")
        db.execute("DELETE FROM points")
        db.executemany("""INSERT INTO points (id,name,domain,summary,content,source,page_start,page_end)
                          VALUES (:id,:name,:domain,:summary,:content,:source,:page_start,:page_end)""", rows)
        if validate is not None:
            db.row_factory = sqlite3.Row
            visible = [dict(row) for row in db.execute(
                "SELECT p.* FROM points p LEFT JOIN edits e USING(id) WHERE coalesce(e.hidden,0)=0")]
            validate(visible)


def read_if_initialized(path: Path) -> list[dict] | None:
    """Distinguish a missing store from an initialized store with no visible materials."""
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='points'").fetchone():
            return None
    return read(path)
