"""Store source materials in SQLite, apply manual edits on read, and replace batches atomically."""

import sqlite3
from contextlib import closing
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


def replace_all(database: Path, rows: list["Material"]) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS points(
            id TEXT PRIMARY KEY, name TEXT, domain TEXT, summary TEXT, content TEXT,
            source TEXT, page_start INTEGER, page_end INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS edits(
            id TEXT PRIMARY KEY, name TEXT, domain TEXT, summary TEXT, hidden INTEGER)""")
        db.execute("DELETE FROM points")
        db.executemany("""INSERT INTO points (id,name,domain,summary,content,source,page_start,page_end)
                          VALUES (:id,:name,:domain,:summary,:content,:source,:page_start,:page_end)""", rows)
