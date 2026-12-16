"""Run explicitly selected offline extraction and review stages."""
import argparse
from dataclasses import replace
from pathlib import Path
from backend.config import settings
from backend.llm.structured_output import configured_llm
from backend.model_config import load_credential
from . import raw_library
from .analysis import analyze, current
from .review import review
from .publication import published


def run(path, config, rows, *, stage='extract', review_config=None, complete=None):
    """Return counts by stage without implicitly enabling review."""
    if stage not in {'extract', 'review', 'all'}:
        raise ValueError('unknown stage')
    counts = {}
    if stage in {'extract', 'all'}:
        counts['extract'] = analyze(path, config, rows, complete=complete)
    if stage in {'review', 'all'}:
        candidates = current(path, config, rows)
        counts['review'] = review(path, review_config or config, candidates, complete=complete)
        counts['review']['candidates'] = len(candidates)
        counts['review']['missing_candidates'] = len(rows) - len(candidates)
        counts['review']['published'] = len(published(path, config, review_config or config, rows))
    return counts


def main():
    """Return counts by stage without implicitly enabling review."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--stage', choices=('extract', 'review', 'all'), default='extract')
    parser.add_argument('--review-model')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--ids', nargs='+')
    group.add_argument('--all', action='store_true')
    args = parser.parse_args()
    settings.knowledge_db = args.database
    rows = raw_library()
    if args.ids:
        index = {row['id']: row for row in rows}
        if set(args.ids) - index.keys():
            parser.error('unknown material IDs')
        rows = [index[k] for k in dict.fromkeys(args.ids)]
    load_credential()
    config = configured_llm()
    review_config = replace(config, model=args.review_model) if args.review_model else config
    counts = run(args.database, config, rows, stage=args.stage, review_config=review_config)
    print(counts['extract'] if args.stage == 'extract' else counts)
    if 'review' in counts:
        print(f"当前候选材料：{counts['review']['candidates']}；缺少候选材料：{counts['review']['missing_candidates']}；发布材料：{counts['review']['published']}")
    if any(value['failed'] or value.get('missing_candidates', 0) for value in counts.values()):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
