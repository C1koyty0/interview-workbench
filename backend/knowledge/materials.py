"""Query materials and apply curated topic mappings."""


import json
from pathlib import Path

from backend.knowledge import store as knowledge_store
from backend.config import settings


def catalog() -> list[dict]:
    path = settings.knowledge_db
    return knowledge_store.catalog(path) if path is not None else []


def read(ids: list[str]) -> list[dict]:
    path = settings.knowledge_db
    return knowledge_store.read(path, ids) if path is not None else []


def raw_library(path: Path | None = None) -> list[dict]:
    """Merge only explicitly linked sources. Matching titles do not establish equivalence."""
    path = path if path is not None else settings.knowledge_db
    if path is None:
        return []
    rows = knowledge_store.read_if_initialized(path)
    if rows is None:
        return []
    try:
        return merge_topics(rows, path)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise MaterialReadError(str(exc)) from exc


class MaterialReadError(ValueError):
    """A stored topic mapping could not be applied to the current materials."""


def merge_topics(rows: list[dict], path: Path) -> list[dict]:
    """Validate curated references and combine their visible source materials."""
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
