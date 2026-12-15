"""Read-only structural audit. Run from the repository root, keep output local."""

import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path


def audit(database: Path) -> dict:
    statuses = Counter()
    questions = unlinked = dimensions = 0
    metrics = []
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        for status, plan, steps, prompt, model in db.execute(
            'SELECT status,plan,steps,prompt_hash,model FROM interview_plans ORDER BY id'
        ):
            statuses[status] += 1
            content = json.loads(plan or 'null') or {}
            if status == 'complete':
                dimensions += len(content['dimensions'])
                questions += len(content['questions'])
                unlinked += sum(q.get('source_point_refs') == [] for q in content['questions'])
            stages = json.loads(steps or 'null') or {}
            attempts = [a for task in stages.values() for a in task['attempts']]
            calls = [((a.get('usage') or {}).get('calls') if name == 'selection' else 1)
                     for name, task in stages.items() for a in task['attempts']]
            tokens = [(a.get('usage') or {}).get('total_tokens') for a in attempts]
            durations = [a.get('duration_ms') for a in attempts]
            metrics.append(dict(
                status=status, prompt_hash=prompt, model=model,
                model_calls=sum(calls) if calls and None not in calls else None,
                attempts=len(attempts) if stages else None,
                failed_attempts=sum(a['status'] == 'failed' for a in attempts) if stages else None,
                recorded_tokens=sum(tokens) if tokens and None not in tokens else None,
                recorded_ms=sum(durations) if durations and None not in durations else None,
            ))
    return dict(statuses=dict(statuses), dimensions=dimensions, questions=questions,
                without_resume_refs=unlinked, plans=metrics)


if __name__ == '__main__':
    print(json.dumps(audit(Path(sys.argv[1] if len(sys.argv) > 1 else 'data/interviews.db')), indent=2))
