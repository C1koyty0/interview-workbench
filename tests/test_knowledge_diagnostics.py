import json
import sqlite3

import pytest

from backend.knowledge import analysis, review
from backend.llm.transport import ChatResponse, LLMConfig


@pytest.mark.parametrize('stage', ['extract', 'review'])
@pytest.mark.parametrize('reason,content,refusal,error', [
    ('stop', 'invalid json', None, 'schema'),
    ('content_filter', 'secret', None, 'content_filter'),
    ('stop', 'secret', 'private refusal', 'refusal'),
    ('length', 'secret', None, 'truncated'),
    ('stop', '', None, 'empty_response'),
    ('private finish', 'secret', None, 'unexpected_finish'),
    (None, None, None, 'empty_response'),
])
def test_stage_failure_metadata(tmp_path, stage, reason, content, refusal, error):
    row = dict(id='s', name='n', domain='d', content='text')
    candidate = dict(source=row, claims=[dict(id='c', conclusion='claim', quote='text')], version=1)
    config = LLMConfig('https://example.test', 'secret', 'requested-model')
    path = tmp_path / 'tasks.db'
    calls = []

    def complete(config, request):
        assert request.capture_content is False
        calls.append(request)
        return ChatResponse(dict(content=content, refusal=refusal), reason, {'private': 'usage'}, 'private-model', None)

    run, rows = (analysis.analyze, [row]) if stage == 'extract' else (review.review, [candidate])
    for _ in range(2):
        counts = run(path, config, rows, complete=complete)
        assert counts['failed'] == 1 and counts['committed'] == 0
    assert len(calls) == 2
    with sqlite3.connect(path) as db:
        records = db.execute('SELECT error,model,usage,diagnostics FROM knowledge_attempts JOIN knowledge_attempt_diagnostics USING(token)').fetchall()
        assert db.execute('SELECT result FROM knowledge_tasks').fetchone()[0] is None
    for code, model, usage, diagnostic in records:
        assert code == error and model == 'requested-model' and usage is None
        diagnostic = json.loads(diagnostic)
        assert diagnostic['finish_reason'] == ('other' if reason == 'private finish' else reason)
        assert diagnostic['max_tokens'] == 4096
        assert diagnostic['elapsed_seconds'] >= 0


def test_legacy_positional_attempt_insert(tmp_path):
    from backend.knowledge.tasks import Tasks
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE knowledge_attempts(token TEXT PRIMARY KEY, material TEXT, input_hash TEXT, stage TEXT, contract TEXT, started REAL, expires REAL, state TEXT, model TEXT, usage TEXT, error TEXT)")
        db.execute("INSERT INTO knowledge_attempts VALUES('old','m','i','s','c',0,1,'succeeded','model','{}',NULL)")
        db.execute("CREATE TABLE knowledge_tasks(material TEXT, input_hash TEXT, stage TEXT, contract TEXT, state TEXT NOT NULL, token TEXT, expires REAL, result TEXT, PRIMARY KEY(material,input_hash,stage,contract))")
        db.execute("INSERT INTO knowledge_tasks VALUES('m','i','s','c','succeeded','old',1,?)", (json.dumps({'legacy': True}),))
    tasks = Tasks(path)
    assert tasks.history(('m', 'i', 's', 'c')) == {'legacy': True}
    assert tasks.claim(('m', 'i', 's', 'c'), 10) == ('cached', {'legacy': True})
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT usage FROM knowledge_attempts WHERE token='old'").fetchone()[0] == '{}'

        db.execute("INSERT INTO knowledge_attempts VALUES('new','m','i','s','c',0,1,'succeeded','model','{}',NULL)")
        assert db.execute('SELECT count(*) FROM knowledge_attempts').fetchone()[0] == 2
        assert len(db.execute('PRAGMA table_info(knowledge_attempts)').fetchall()) == 11
