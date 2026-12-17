"""Project current reviewed claims and keep explicit human decisions auditable."""
import json
import sqlite3
from contextlib import closing, contextmanager
from . import analysis, review
from .tasks import TaskHistory, digest
from pathlib import Path
from backend.llm.transport import LLMConfig


@contextmanager
def decision_connection(path, connection):
    """Own transactions only when the caller does not supply a connection."""
    if connection is not None:
        yield connection
    else:
        with closing(sqlite3.connect(path, timeout=30)) as db, db:
            yield db


def _context(candidate, config):
    return digest(candidate)


def decide(path, extract_config, review_config, rows, claim_id, decision, reason, *, actor, connection=None):
    """Append a human override scoped to an exact current extraction; later decisions override earlier ones."""
    if decision not in {'accept', 'reject', 'uncertain'}:
        raise ValueError('invalid decision')
    if not isinstance(reason, str) or not reason.strip() or not isinstance(actor, str) or not actor.strip():
        raise ValueError('actor and reason are required')
    candidates = analysis.current(path, extract_config, rows)
    matches = [c for c in candidates if any(claim['id'] == claim_id for claim in c['claims'])]
    if len(matches) != 1:
        raise ValueError('claim is not current')
    entries = reviewed(TaskHistory(path), matches[0], review_config)
    if entries is None:
        raise ValueError('current complete review required')
    claim = next(c for c in matches[0]['claims'] if c['id'] == claim_id)
    if decision == 'accept' and claim_result(claim, entries[claim_id], decision, 'human', matches[0]['source']['content'])['blockers']:
        raise ValueError('accept has unresolved issues or invalid evidence')
    context = _context(matches[0], review_config)
    with decision_connection(path, connection) as db:
        db.execute('CREATE TABLE IF NOT EXISTS knowledge_human_decisions (sequence INTEGER PRIMARY KEY AUTOINCREMENT, context TEXT NOT NULL, claim_id TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL, review_context TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
        cursor = db.execute('INSERT INTO knowledge_human_decisions(context,claim_id,decision,reason,actor,review_context) VALUES(?,?,?,?,?,?)', (context, claim_id, decision, reason.strip(), actor.strip(), json.dumps(review.work_key(matches[0], review_config))))
        return dict(sequence=cursor.lastrowid, claim_id=claim_id, decision=decision, reason=reason.strip(), actor=actor.strip())


def claim_result(claim: dict, entry: dict, decision: str, origin: str, content: str) -> dict:
    """Keep admission and its explanations identical for every projection."""
    blockers = []
    if entry['issues']:
        blockers.append('issues')
    quote = claim.get('quote')
    if not isinstance(quote, str) or not quote.strip() or quote not in content:
        blockers.append('quote')
    return dict(decision=decision, origin=origin, publishable=decision == 'accept' and not blockers,
                blockers=blockers)


@contextmanager
def override_connection(path: Path, connection: sqlite3.Connection | None = None):
    """Share a read-only override lookup without owning a caller's connection."""
    if connection is not None:
        yield connection
    else:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
            yield db


def effective(path: Path, candidate: dict, entries: dict | None, config: LLMConfig, *,
              connection: sqlite3.Connection | None = None) -> dict | None:
    """Apply the latest human override in the current extraction context."""
    if entries is None:
        return None
    with override_connection(path, connection) as db:
        has_decisions = db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_human_decisions'").fetchone()
        overrides = dict(db.execute(
            'SELECT claim_id,decision FROM knowledge_human_decisions WHERE context=? ORDER BY sequence',
            (_context(candidate, config),))) if has_decisions else {}
    return {claim['id']: claim_result(
        claim, entries[claim['id']], overrides.get(claim['id'], entries[claim['id']]['decision']),
        'human' if claim['id'] in overrides else 'model', candidate['source']['content'])
        for claim in candidate['claims']}


def published(path, extract_config, review_config, rows):
    """Expose accepted conclusions only; source text and rejected claims stay in audit storage."""
    tasks = TaskHistory(path)
    result = []
    candidates = analysis.current(path, extract_config, rows)
    if not candidates:
        return result
    with override_connection(path) as db:
        for candidate in candidates:
            decisions = effective(path, candidate, reviewed(tasks, candidate, review_config), review_config, connection=db)
            if decisions is None:
                continue
            accepted = [claim['conclusion'] for claim in candidate['claims'] if decisions[claim['id']]['publishable']]
            if accepted:
                source = candidate['source']
                content = '\n'.join(accepted)
                result.append(dict(id=source['id'], name=source['name'], domain=source['domain'], summary=content, content=content))
    return result




def history(path, claim_id=None):
    """Return immutable human decisions in insertion order, including their audit context."""
    if not Path(path).exists():
        return []
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_human_decisions'").fetchone():
            return []
        db.row_factory = sqlite3.Row
        sql = 'SELECT * FROM knowledge_human_decisions'
        return [dict(row) for row in db.execute(sql + (' WHERE claim_id=?' if claim_id else '') + ' ORDER BY sequence', (claim_id,) if claim_id else ())]


def reviewed(tasks, candidate, config):
    """Reject malformed or incomplete cached review records before applying overrides."""
    try:
        record = tasks.history(review.work_key(candidate, config))
    except json.JSONDecodeError:
        return None
    try:
        if not isinstance(record, dict) or record.get('origin') != 'model':
            return None
        entries = review.Decisions.model_validate({'decisions': record['decisions']}).decisions
        ids = [entry.id for entry in entries]
        if len(ids) != len(set(ids)) or set(ids) != {c['id'] for c in candidate['claims']}:
            return None
        if any(not entry.reason.strip() or any(not issue.strip() for issue in entry.issues) for entry in entries):
            return None
        return {entry.id: entry.model_dump() for entry in entries}
    except (ValueError, KeyError, TypeError):
        return None


def decide_current(path, extract_config, review_config, claim_id, decision, reason, *, actor):
    """Freeze material replacement while validating and recording a human decision."""
    from .materials import raw_library
    path = Path(path)
    if not path.exists():
        raise ValueError('no current candidates')
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        return decide(path, extract_config, review_config, raw_library(path), claim_id,
                      decision, reason, actor=actor, connection=db)
