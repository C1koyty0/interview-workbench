"""Offline PDF import and opt-in read-only knowledge lookup."""

import argparse
import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

from pypdf import PdfReader

from backend.config import settings


def _query(ids: list[str] | None) -> list[dict]:
    path = settings.knowledge_db
    if path is None or ids == []:
        return []
    sql = """SELECT p.id, coalesce(e.name,p.name) AS name,
             coalesce(e.domain,p.domain) AS domain, coalesce(e.summary,p.summary) AS summary"""
    if ids is not None:
        sql += ", content, source, page_start, page_end"
    sql += " FROM points p LEFT JOIN edits e USING(id) WHERE coalesce(e.hidden,0)=0"
    if ids is not None:
        sql += " AND p.id IN (" + ",".join("?" for _ in ids) + ")"
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute(sql + " ORDER BY p.rowid", ids or [])]
    if ids is None:
        return rows
    found = {row["id"]: row for row in rows}
    return [found[key] for key in dict.fromkeys(ids) if key in found]


def catalog() -> list[dict]:
    return _query(None)


def read(ids: list[str]) -> list[dict]:
    return _query(ids)


def raw_library() -> list[dict]:
    """按人工核对的来源归并，未整理条目保留原引用，不用同名猜测等价关系。"""
    ids = [row['id'] for row in catalog()]
    rows = read(ids)
    if len(rows) != len(ids) or {row['id'] for row in rows} != set(ids):
        raise ValueError('knowledge_changed')
    path = settings.knowledge_db
    if path is None or not path.with_suffix('.topics.json').is_file():
        return rows
    topics = json.loads(path.with_suffix('.topics.json').read_text(encoding='utf-8'))
    if not isinstance(topics, list):
        raise ValueError('invalid_topics')
    remaining = {row['id']: row for row in rows}
    seen = set(ids)
    merged = []
    for topic in topics:
        if (not isinstance(topic, dict) or not all(isinstance(topic.get(k), str) and topic[k].strip()
                for k in ('id', 'name', 'summary', 'domain')) or topic['id'] in seen):
            raise ValueError('invalid_topic')
        refs = topic.get('sources')
        if (not isinstance(refs, list) or not refs or any(not isinstance(k, str) or k not in remaining for k in refs)
                or len(set(refs)) != len(refs)):
            raise ValueError('invalid_topic_sources')
        seen.add(topic['id'])
        sources = [remaining.pop(k) for k in refs]
        merged.append({**{k: topic[k] for k in ('id', 'name', 'summary', 'domain')},
                       'content': '\n\n'.join(row['content'] for row in sources),
                       'sources': [{k: row[k] for k in ('source', 'page_start', 'page_end')} for row in sources]})
    return merged + list(remaining.values())


def planning_library() -> list[dict]:
    """读取与当前原始资料和整理契约一致的知识点，禁止回退到未整理的摘录。"""
    from backend.knowledge_analysis import published

    if settings.knowledge_db is None:
        return []
    return published(settings.knowledge_db, raw_library())


def _outline(reader, items, depth=0):
    for item in items:
        if isinstance(item, list):
            yield from _outline(reader, item, depth + 1)
        else:
            yield depth, item.title, reader.get_destination_page_number(item)


def _sections(pages, outline):
    if not outline:
        for page, text in enumerate(pages):
            for match in re.finditer(r"(?m)^[ \t]*「([^「」\n]{2,50})」[ \t]*$", text):
                yield page, match.start(), match.end(), match[1]
        return

    flat = all(depth == 0 for depth, _, _ in outline)
    previous, cursor = -1, 0
    skip = False
    for depth, title, page in outline:
        if depth > 1:
            continue
        if depth == 0:
            skip = title.startswith("第零节") or title.endswith("配套教程")
        if page != previous:
            previous, cursor = page, 0
        title = unicodedata.normalize("NFKC", title).strip()
        pattern = r"\s*".join(map(re.escape, "".join(title.split())))
        match = re.compile(pattern).search(pages[page], cursor)
        # Some PDFs map individual glyphs to unrelated characters in the text layer.
        number = re.match(r"^\d+\.", title)
        if not match and number:
            fallback = re.compile(r"(?m)^[ \t]*" + re.escape(number[0]) + r"(?!\d).+")
            match = fallback.search(pages[page], cursor)
        if not match:
            print(f"未定位书签，第 {page + 1} 页")
            continue
        cursor = match.end()
        name = re.sub(r"^\d+\.\s*", "", title) if (depth or flat) and not skip else None
        yield page, match.start(), cursor, name


def _points(source, texts, outline):
    source = unicodedata.normalize("NFC", source)
    domain = re.sub(r"^面渣逆袭[- ]*|篇$|核心知识点.*$", "", Path(source).stem).strip()
    if "并发编程" in domain:
        domain = "Java 并发编程"
    pages = [unicodedata.normalize("NFKC", text) for text in texts]
    sections = list(_sections(pages, outline))
    sections.append((len(pages), 0, 0, None))
    for (start, _, offset, name), (end, stop, _, _) in zip(sections, sections[1:]):
        if not name:
            continue
        parts = pages[start:end]
        if end < len(pages):
            parts.append(pages[end][:stop])
        parts[0] = parts[0][offset:]
        while parts and not parts[-1].strip():
            parts.pop()
        if not parts:
            continue
        content = "\n".join(parts).strip()
        key = f"{source}\0{start}\0{offset}\0{name}"
        point_id = hashlib.sha256(key.encode()).hexdigest()[:16]
        summary = " ".join(content.split())[:64]
        yield point_id, name, domain, summary, content, source, start + 1, start + len(parts)


def _extract(path: Path):
    reader = PdfReader(path)
    return [page.extract_text() for page in reader.pages], list(_outline(reader, reader.outline))


def build(directory: Path, database: Path) -> int:
    files = sorted(p for p in directory.iterdir() if p.suffix.lower() == ".pdf" and p.is_file())
    if not files:
        raise ValueError("目录中没有 PDF")
    rows = []
    for path in files:
        points = list(_points(path.name, *_extract(path)))
        if not points:
            raise ValueError(f"没有可识别的知识点 {path.name}")
        print(path.name, len(points), flush=True)
        rows.extend(points)
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS points(
            id TEXT PRIMARY KEY, name TEXT, domain TEXT, summary TEXT, content TEXT,
            source TEXT, page_start INTEGER, page_end INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS edits(
            id TEXT PRIMARY KEY, name TEXT, domain TEXT, summary TEXT, hidden INTEGER)""")
        db.execute("DELETE FROM points")
        db.executemany("INSERT INTO points VALUES(?,?,?,?,?,?,?,?)", rows)
    return len(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--database", type=Path, default=Path("local/knowledge.db"))
    args = parser.parse_args()
    print(build(args.directory, args.database))
