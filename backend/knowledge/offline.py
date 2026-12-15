"""Run only after explicitly choosing material IDs or --all."""
import argparse
from pathlib import Path
from backend.config import settings
from backend.llm.structured_output import configured_llm
from backend.model_config import load_credential
from . import raw_library
from .analysis import analyze


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--database', type=Path, required=True)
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
    counts = analyze(args.database, configured_llm(), rows)
    print(counts)
    if counts['failed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
