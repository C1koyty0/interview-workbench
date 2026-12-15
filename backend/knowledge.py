"""组合材料查询与人工归并，为命令行提供目录导入入口。"""

import argparse
import json
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import BinaryIO

from backend import knowledge_store
from backend.config import settings
from backend.knowledge_pdf import import_pdfs


def catalog() -> list[dict]:
    path = settings.knowledge_db
    return knowledge_store.catalog(path) if path is not None else []


def read(ids: list[str]) -> list[dict]:
    path = settings.knowledge_db
    return knowledge_store.read(path, ids) if path is not None else []


def raw_library() -> list[dict]:
    """按人工核对的来源归并，未整理条目保留原引用，不用同名猜测等价关系。"""
    path = settings.knowledge_db
    if path is None:
        return []
    rows = knowledge_store.read(path)
    if not path.with_suffix('.topics.json').is_file():
        return rows
    topics = json.loads(path.with_suffix('.topics.json').read_text(encoding='utf-8'))
    if not isinstance(topics, list):
        raise ValueError('invalid_topics')
    remaining = {row['id']: row for row in rows}
    seen = set(remaining)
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


def _directory_sources(directory: Path) -> Iterator[tuple[str, BinaryIO]]:
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() == ".pdf" and path.is_file():
            with path.open("rb") as stream:
                yield path.name, stream


def build(directory: Path, database: Path) -> int:
    return import_pdfs(_directory_sources(directory), partial(knowledge_store.replace_all, database))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--database", type=Path, default=Path("local/knowledge.db"))
    args = parser.parse_args()
    print(build(args.directory, args.database))
