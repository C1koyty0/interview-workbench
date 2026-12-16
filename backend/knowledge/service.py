"""Execute explicitly selected knowledge processing stages."""
from dataclasses import replace
from pathlib import Path
from backend.llm.transport import LLMConfig
from backend.tracing import mark_failure, span

from .analysis import analyze, current
from .review import review
from .publication import published


def run(path: str | Path, config: LLMConfig, rows: list[dict], *, stage: str = 'extract',
        review_config: LLMConfig | None = None, complete=None) -> dict[str, dict]:
    """Return counts by stage without implicitly enabling review."""
    if stage not in {'extract', 'review', 'all'}:
        raise ValueError('unknown stage')
    counts = {}
    if stage in {'extract', 'all'}:
        with span('knowledge.extract'):
            counts['extract'] = analyze(path, config, rows, complete=complete)
            if any(counts['extract'].get(key, 0) for key in ('failed', 'discarded', 'skipped')):
                mark_failure('knowledge_extract_incomplete')
    if stage in {'review', 'all'}:
        candidates = current(path, config, rows)
        with span('knowledge.review'):
            counts['review'] = review(path, review_config or config, candidates, complete=complete)
            if len(candidates) != len(rows) or any(counts['review'].get(key, 0) for key in ('failed', 'discarded', 'skipped')):
                mark_failure('knowledge_review_incomplete')
        counts['review']['candidates'] = len(candidates)
        counts['review']['missing_candidates'] = len(rows) - len(candidates)
        counts['review']['published'] = len(published(path, config, review_config or config, rows))
    return counts


def configs(config: LLMConfig, review_model: str | None = None) -> tuple[LLMConfig, LLMConfig]:
    """Compose extraction and review settings without loading application state."""
    if review_model is not None and not review_model.strip():
        raise ValueError('empty review model')
    return config, replace(config, model=review_model) if review_model is not None else config
