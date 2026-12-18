"""Verify management projections through HTTP using offline synthetic materials."""
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.config import settings
from backend.knowledge import jobs, publication, review, router as knowledge_router
from backend.llm import transport
from tests.test_knowledge import _pdf_stream


@pytest.fixture
def console(tmp_path, monkeypatch):
    path = tmp_path / 'knowledge.db'
    config = transport.LLMConfig('https://invalid.example', 'synthetic-private-api-key', 'extract')
    monkeypatch.setattr(settings, 'knowledge_db', path)
    monkeypatch.setattr(knowledge_router, 'configured_llm', lambda: config)

    class ImmediateThread:
        def __init__(self, target, args, **kwargs):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(jobs, 'Thread', ImmediateThread)
    app = FastAPI()
    app.include_router(knowledge_router.router)
    return TestClient(app), path, config


def upload(client):
    result = client.post('/api/knowledge/imports', files={'files': ('synthetic.pdf', _pdf_stream(), 'application/pdf')})
    assert result.status_code == 200, result.text
    return client.get('/api/knowledge/materials').json()[0]['id']


def mock_transport(monkeypatch, decisions):
    def complete(config, request):
        payload = json.loads(request.messages[-1]['content'])
        result = ({'claims': [dict(conclusion=f'Claim {i}', quote='Example') for i in range(len(decisions))]}
                  if 'claims' not in payload else
                  {'decisions': [dict(id=claim['id'], decision=decision, issues=issues, reason='核实依据')
                                 for claim, (decision, issues) in zip(payload['claims'], decisions)]})
        return transport.ChatResponse({'content': json.dumps(result)}, 'stop', {}, config.model, None)

    monkeypatch.setattr(transport, 'complete', complete)


def process(client, stage='all', **extra):
    response = client.post('/api/knowledge/jobs', json=dict(all=True, stage=stage, **extra))
    assert response.status_code == 202, response.text
    job = client.get('/api/knowledge/jobs/' + response.json()['id'])
    assert job.status_code == 200, job.text
    assert job.json()['state'] == 'succeeded', job.json()
    return job.json()


def test_job_order_limit_metadata_and_corrupt_progress(console, monkeypatch):
    client, path, _ = console
    upload(client)
    mock_transport(monkeypatch, [('accept', [])])
    ids = [process(client, stage='extract')['id'] for _ in range(23)]
    ordered = [ids[index] for index in sorted(range(len(ids)), key=lambda index: (index * 7) % 23, reverse=True)]
    with sqlite3.connect(path) as db:
        for index, job_id in enumerate(ids):
            db.execute('UPDATE knowledge_jobs SET created=? WHERE id=?',
                       (f'2026-01-01T00:00:{(index * 7) % 23:02d}+00:00', job_id))
        db.execute('UPDATE knowledge_jobs SET progress=? WHERE id=?', ('{', ordered[1]))
    response = client.get('/api/knowledge/jobs')
    assert response.status_code == 200
    rows = response.json()
    assert [row['id'] for row in rows] == ordered[:20]
    assert all(row['stage'] == 'extract' for row in rows)
    assert all(datetime.fromisoformat(row['created']).utcoffset().total_seconds() == 0 for row in rows)
    assert rows[1]['progress'] is None
    assert '进度数据损坏' in rows[1]['error']
    assert rows[0]['progress']['completed'] == 1
    assert client.get('/api/knowledge/jobs/' + ordered[0]).json() == rows[0]


def test_legacy_jobs_read_does_not_migrate_but_creation_does(console, monkeypatch):
    client, path, _ = console
    upload(client)
    progress = dict(completed=0, total=1, counts={})
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE knowledge_jobs(id TEXT PRIMARY KEY,state TEXT,snapshot TEXT,progress TEXT,error TEXT)')
        db.execute('INSERT INTO knowledge_jobs VALUES(?,?,?,?,?)', ('legacy', 'succeeded', 'old', json.dumps(progress), None))
    legacy = client.get('/api/knowledge/jobs').json()
    assert legacy == [dict(id='legacy', state='succeeded', stage=None, created=None, progress=progress, error=None)]
    assert client.get('/api/knowledge/jobs/legacy').json() == legacy[0]
    with sqlite3.connect(path) as db:
        assert [row[1] for row in db.execute('PRAGMA table_info(knowledge_jobs)')] == [
            'id', 'state', 'snapshot', 'progress', 'error']
    mock_transport(monkeypatch, [('accept', [])])
    new = process(client, 'all')
    assert new['stage'] == 'all' and new['created']
    assert client.get('/api/knowledge/jobs').json()[1] == legacy[0]


def test_empty_job_and_material_reads_remain_read_only(console, monkeypatch):
    client, path, config = console
    monkeypatch.setattr(knowledge_router, 'configured_llm', lambda: replace(config, api_key=''))
    for route in ('jobs', 'materials', 'published'):
        assert client.get('/api/knowledge/' + route).json() == []
    assert not path.exists()
    with sqlite3.connect(path):
        pass
    for route in ('jobs', 'materials', 'published'):
        assert client.get('/api/knowledge/' + route).json() == []
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT name FROM sqlite_master').fetchall() == []


def test_job_list_retries_pending_recovery(console, monkeypatch):
    client, path, _ = console
    upload(client)
    with jobs.connection(path, initialize=True) as db:
        db.execute('INSERT INTO knowledge_jobs(id,state,snapshot,progress,error) VALUES(?,?,?,?,NULL)', ('old', 'running', 'old', '{}'))
    monkeypatch.setitem(jobs._pending, path, None)
    assert client.get('/api/knowledge/jobs').json()[0]['state'] == 'interrupted'


@pytest.mark.parametrize('progress', [
    None, '[]', 'null', '{}', '{"completed":NaN}', '{"total":Infinity}',
    '{"completed":0,"total":1e309,"counts":{}}',
    '{"completed":true,"total":1,"counts":{}}',
    '{"completed":0,"total":1.0,"counts":{}}',
    '{"completed":0,"total":1,"counts":[]}',
    '{"completed":0,"total":1,"counts":{"extract":[]}}',
    '{"completed":0,"total":1,"counts":{"extract":{"calls":false}}}',
    '{"completed":0,"total":1,"counts":{"extract":{"calls":1.5}}}',
    pytest.param('{"completed":0,"total":1,"counts":{"review":{"nested":' + '{"x":' * 400
                 + '1' + '}' * 400 + '}}}', id='deeply-nested'),
])
def test_invalid_job_progress_is_isolated(console, progress):
    client, path, _ = console
    upload(client)
    with jobs.connection(path, initialize=True) as db:
        db.executemany('INSERT INTO knowledge_jobs(id,state,snapshot,progress,error) VALUES(?,?,?,?,NULL)', [
            ('valid', 'succeeded', 'first', '{"completed":1,"total":1,"counts":{}}'),
            ('invalid', 'failed', 'second', progress),
        ])
    response = client.get('/api/knowledge/jobs')
    assert response.status_code == 200
    invalid, valid = response.json()
    assert invalid['id'] == 'invalid' and invalid['progress'] is None
    assert invalid['error'] == '加工批次进度数据损坏'
    assert valid['id'] == 'valid' and valid['progress']['completed'] == 1
    response = client.get('/api/knowledge/jobs/invalid')
    assert response.status_code == 500
    assert response.json()['detail'] == '加工批次进度数据损坏'


def test_status_lifecycle_and_current_review_model(console, monkeypatch):
    client, path, config = console
    material_id = upload(client)
    expected = dict(extracted=False, reviewed=False, claims=0, accept=0, reject=0, uncertain=0, published=0)
    assert client.get('/api/knowledge/materials').json()[0]['status'] == expected
    mock_transport(monkeypatch, [('accept', [])])
    process(client, 'extract')
    expected.update(extracted=True, claims=1)
    assert client.get('/api/knowledge/materials').json()[0]['status'] == expected
    detail_url = '/api/knowledge/materials/' + material_id
    assert client.get(detail_url).json()['effective'] is None
    process(client, 'review', review_model='reviewer')
    assert client.get('/api/knowledge/materials').json()[0]['status'] == expected
    expected.update(reviewed=True, accept=1, published=1)
    assert client.get('/api/knowledge/materials?review_model=reviewer').json()[0]['status'] == expected
    claim = client.get(detail_url + '?review_model=reviewer').json()['candidate']['claims'][0]
    result = client.post('/api/knowledge/decisions', json=dict(
        claim_id=claim['id'], decision='reject', actor='审核人', reason='人工核对', review_model='reviewer'))
    assert result.status_code == 200, result.text
    expected.update(accept=0, reject=1, published=0)
    assert client.get('/api/knowledge/materials?review_model=reviewer').json()[0]['status'] == expected
    assert client.get('/api/knowledge/published?review_model=reviewer').json() == []
    assert not client.get('/api/knowledge/materials').json()[0]['status']['reviewed']
    assert config.api_key.encode() not in path.read_bytes()


def test_effective_projection_matches_publication_and_human_overrides(console, monkeypatch):
    client, _, _ = console
    material_id = upload(client)
    mock_transport(monkeypatch, [('accept', []), ('reject', []), ('uncertain', []), ('accept', ['scope'])])
    process(client)
    detail_url = '/api/knowledge/materials/' + material_id
    detail = client.get(detail_url).json()
    claims = detail['candidate']['claims']
    effective = detail['effective']
    for claim, (decision, blockers) in zip(claims, [
        ('accept', []), ('reject', []), ('uncertain', []), ('accept', ['issues'])
    ]):
        assert effective[claim['id']] == dict(
            decision=decision, origin='model', publishable=decision == 'accept' and not blockers, blockers=blockers)
    published = client.get('/api/knowledge/published').json()
    assert published[0]['content'] == '\n'.join(c['conclusion'] for c in claims if effective[c['id']]['publishable'])
    assert client.get('/api/knowledge/materials').json()[0]['status'] == dict(
        extracted=True, reviewed=True, claims=4, accept=2, reject=1, uncertain=1, published=1)
    for claim, decision in [(claims[0], 'reject'), (claims[1], 'accept'), (claims[1], 'uncertain')]:
        response = client.post('/api/knowledge/decisions', json=dict(
            claim_id=claim['id'], decision=decision, actor='审核人', reason='人工核对'))
        assert response.status_code == 200, response.text
        detail = client.get(detail_url).json()
        assert detail['effective'][claim['id']] == dict(
            decision=decision, origin='human', publishable=decision == 'accept', blockers=[])
        contents = [c['conclusion'] for c in claims if detail['effective'][c['id']]['publishable']]
        published = client.get('/api/knowledge/published').json()
        assert [r['content'] for r in published] == (['\n'.join(contents)] if contents else [])
    assert client.post('/api/knowledge/decisions', json=dict(
        claim_id=claims[-1]['id'], decision='accept', actor='审核人', reason='不能绕过问题')).status_code == 422


@pytest.mark.parametrize('quote', [' ', None, 123, 'missing'])
def test_invalid_cached_quote_is_explained_and_never_published(console, monkeypatch, quote):
    client, path, config = console
    material_id = upload(client)
    mock_transport(monkeypatch, [('accept', [])])
    process(client, 'extract')
    detail_url = '/api/knowledge/materials/' + material_id
    candidate = client.get(detail_url).json()['candidate']
    if quote == 'missing':
        del candidate['claims'][0]['quote']
    else:
        candidate['claims'][0]['quote'] = quote
    with sqlite3.connect(path) as db:
        db.execute("UPDATE knowledge_tasks SET result=? WHERE stage='extract'", (json.dumps(candidate),))
    # Model transport normally prevents this; old or damaged cached candidates must still fail admission.
    key = review.work_key(candidate, config)
    result = dict(origin='model', decisions=[dict(
        id=candidate['claims'][0]['id'], decision='accept', reason='核实依据', issues=[])])
    with sqlite3.connect(path) as db:
        db.execute('INSERT INTO knowledge_tasks(material,input_hash,stage,contract,state,result) VALUES(?,?,?,?,?,?)',
                   (*key, 'succeeded', json.dumps(result)))
    effective = client.get(detail_url).json()['effective'][candidate['claims'][0]['id']]
    assert effective == dict(decision='accept', origin='model', publishable=False, blockers=['quote'])
    assert client.get('/api/knowledge/published').json() == []
    assert client.get('/api/knowledge/materials').json()[0]['status']['published'] == 0


def test_material_summary_reads_library_once(console, monkeypatch):
    client, _, _ = console
    response = client.post('/api/knowledge/imports', files=[
        ('files', ('one.pdf', _pdf_stream(), 'application/pdf')),
        ('files', ('two.pdf', _pdf_stream(), 'application/pdf')),
    ])
    assert response.status_code == 200
    original = knowledge_router.raw_library
    calls = []

    def counted(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(knowledge_router, 'raw_library', counted)
    assert client.get('/api/knowledge/materials').status_code == 200
    assert len(calls) == 1


def test_invalid_review_and_changed_source_have_no_effective_decisions(console, monkeypatch):
    client, path, _ = console
    material_id = upload(client)
    mock_transport(monkeypatch, [('accept', [])])
    process(client)
    detail_url = '/api/knowledge/materials/' + material_id
    with sqlite3.connect(path) as db:
        db.execute("UPDATE knowledge_tasks SET result=? WHERE stage='review'",
                   (json.dumps(dict(origin='model', decisions=[])),))
    detail = client.get(detail_url).json()
    assert detail['candidate'] and detail['review'] is None and detail['effective'] is None
    assert client.get('/api/knowledge/materials').json()[0]['status'] == dict(
        extracted=True, reviewed=False, claims=1, accept=0, reject=0, uncertain=0, published=0)
    assert client.get('/api/knowledge/published').json() == []
    with sqlite3.connect(path) as db:
        db.execute("UPDATE points SET content='A changed source'")
    detail = client.get(detail_url).json()
    assert detail['candidate'] is None and detail['review'] is None and detail['effective'] is None
    assert client.get('/api/knowledge/materials').json()[0]['status'] == dict(
        extracted=False, reviewed=False, claims=0, accept=0, reject=0, uncertain=0, published=0)


@pytest.mark.parametrize('stage', ['extract', 'review', 'all'])
def test_http_created_job_has_actual_utc_timestamp_and_requested_stage(console, monkeypatch, stage):
    client, _, _ = console
    upload(client)
    mock_transport(monkeypatch, [('accept', [])])
    if stage == 'review':
        process(client, 'extract')
    before = datetime.now(timezone.utc)
    job = process(client, stage)
    after = datetime.now(timezone.utc)
    created = datetime.fromisoformat(job['created'])
    assert created.tzinfo is not None
    assert created.utcoffset() == timedelta(0)
    assert before <= created <= after
    assert job['stage'] == stage
    listed = next(row for row in client.get('/api/knowledge/jobs').json() if row['id'] == job['id'])
    assert listed['created'] == job['created'] and listed['stage'] == stage


def test_unconfigured_error_code_is_present(console, monkeypatch):
    client, _, _ = console
    monkeypatch.setattr(settings, 'knowledge_db', None)
    for route in ('materials', 'materials/absent', 'published', 'jobs', 'jobs/absent', 'decisions'):
        response = client.get('/api/knowledge/' + route)
        assert response.status_code == 503
        assert response.json()['detail']['code'] == 'unconfigured'
        assert response.json()['detail']['message'] == '尚未配置知识库'
    response = client.post('/api/knowledge/imports', files={'files': ('synthetic.pdf', _pdf_stream())})
    assert response.status_code == 503 and response.json()['detail']['code'] == 'unconfigured'


def test_storage_error_does_not_claim_to_be_unconfigured(console, monkeypatch):
    client, _, _ = console
    upload(client)

    def unavailable(path):
        raise jobs.JobStorageError('加工批次恢复失败，请稍后重试')

    monkeypatch.setattr(jobs, 'recover_jobs', unavailable)
    responses = [
        client.get('/api/knowledge/jobs'),
        client.get('/api/knowledge/jobs/absent'),
        client.post('/api/knowledge/jobs', json=dict(all=True)),
        client.post('/api/knowledge/imports', files={'files': ('synthetic.pdf', _pdf_stream())}),
    ]
    for response in responses:
        assert response.status_code == 503
        assert 'X-Knowledge-Error' not in response.headers
        assert response.json()['detail'] == '加工批次恢复失败，请稍后重试'


def test_only_existing_materials_conflict_carries_replacement_code(console):
    client, path, _ = console
    upload(client)

    def reimport(replace=False):
        return client.post('/api/knowledge/imports', files={'files': ('synthetic.pdf', _pdf_stream())},
                           data={'replace': 'true'} if replace else {})

    response = reimport()
    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'replace_required'
    assert response.json()['detail']['message'] == '知识库已有材料，请显式设置 replace=true 确认全量替换'
    path.with_suffix('.topics.json').write_text(json.dumps([
        dict(id='topic', name='Topic', domain='Test', summary='Summary', sources=['absent'])
    ]))
    response = reimport(True)
    assert response.status_code == 409
    assert 'X-Knowledge-Error' not in response.headers
    assert response.json()['detail'] == '导入结果与人工归并映射不兼容，请先迁移映射'
    with jobs.connection(path, initialize=True) as db:
        db.execute('INSERT INTO knowledge_jobs(id,state,snapshot,progress,error) VALUES(?,?,?,?,NULL)',
                   ('running', 'running', 'snapshot', '{"completed":0,"total":1,"counts":{}}'))
    response = reimport()
    assert response.status_code == 409
    assert 'X-Knowledge-Error' not in response.headers
    assert response.json()['detail'] == '已有加工批次正在运行，请等待批次结束后导入'


@pytest.mark.parametrize('quote,decision,issues', [
    (None, 'reject', []), (None, 'accept', ['scope']), (42, 'reject', []),
    ({}, 'accept', []), ('missing', 'uncertain', []),
])
def test_malformed_cached_quotes_are_blocked_without_breaking_reads(console, monkeypatch, quote, decision, issues):
    client, path, config = console
    material_id = upload(client)
    mock_transport(monkeypatch, [('accept', [])])
    process(client, 'extract')
    detail_url = '/api/knowledge/materials/' + material_id
    candidate = client.get(detail_url).json()['candidate']
    claim = candidate['claims'][0]
    if quote == 'missing':
        del claim['quote']
    else:
        claim['quote'] = quote
    record = dict(origin='model', decisions=[dict(id=claim['id'], decision=decision, reason='核实依据', issues=issues)])
    with sqlite3.connect(path) as db:
        db.execute("UPDATE knowledge_tasks SET result=? WHERE stage='extract'", (json.dumps(candidate),))
        db.execute('INSERT INTO knowledge_tasks(material,input_hash,stage,contract,state,result) VALUES(?,?,?,?,?,?)',
                   (*review.work_key(candidate, config), 'succeeded', json.dumps(record)))
    response = client.get(detail_url)
    assert response.status_code == 200
    assert response.json()['effective'][claim['id']] == dict(
        decision=decision, origin='model', publishable=False, blockers=(['issues'] if issues else []) + ['quote'])
    response = client.get('/api/knowledge/materials')
    assert response.status_code == 200
    assert response.json()[0]['status']['published'] == 0
    response = client.get('/api/knowledge/published')
    assert response.status_code == 200 and response.json() == []
    response = client.post('/api/knowledge/decisions', json=dict(
        claim_id=claim['id'], decision='accept', actor='审核人', reason='不能绕过引文'))
    assert response.status_code == 422


@pytest.mark.parametrize('route', ['materials', 'published'])
def test_override_reads_share_one_read_only_connection(console, monkeypatch, route):
    client, _, _ = console
    response = client.post('/api/knowledge/imports', files=[
        ('files', ('one.pdf', _pdf_stream())), ('files', ('two.pdf', _pdf_stream())),
        ('files', ('three.pdf', _pdf_stream())),
    ])
    assert response.status_code == 200
    mock_transport(monkeypatch, [('accept', [])])
    process(client)
    original = publication.override_connection
    opened = []
    borrowed = []

    @contextmanager
    def counted(path, connection=None):
        with original(path, connection) as db:
            (opened if connection is None else borrowed).append(db)
            yield db

    monkeypatch.setattr(publication, 'override_connection', counted)
    response = client.get('/api/knowledge/' + route)
    assert response.status_code == 200
    assert len(response.json()) == 3
    assert len(opened) == 1 and len(borrowed) == 3
    assert all(db is opened[0] for db in borrowed)


@pytest.mark.parametrize('quote', ['Example\nPDF', 'Synthetic non-source quote'])
def test_nonliteral_model_quote_can_be_reviewed_and_accepted(console, monkeypatch, quote):
    client, _, _ = console
    material_id = upload(client)

    def complete(config, request):
        payload = json.loads(request.messages[-1]['content'])
        result = ({'claims': [dict(conclusion='Synthetic conclusion', quote=quote)]}
                  if 'claims' not in payload else {'decisions': [dict(
                      id=payload['claims'][0]['id'], decision='uncertain', reason='Synthetic review', issues=[])]})
        return transport.ChatResponse({'content': json.dumps(result)}, 'stop', {}, config.model, None)

    monkeypatch.setattr(transport, 'complete', complete)
    process(client)
    detail_url = '/api/knowledge/materials/' + material_id
    detail = client.get(detail_url).json()
    claim = detail['candidate']['claims'][0]
    assert claim['quote'] == quote
    assert quote not in detail['material']['content']
    assert client.get('/api/knowledge/published').json() == []
    response = client.post('/api/knowledge/decisions', json=dict(
        claim_id=claim['id'], decision='accept', actor='Synthetic reviewer', reason='Synthetic check'))
    assert response.status_code == 200, response.text
    assert client.get(detail_url).json()['effective'][claim['id']]['publishable'] is True
    assert client.get('/api/knowledge/published').json()[0]['content'] == 'Synthetic conclusion'
    assert client.get('/api/knowledge/materials').json()[0]['status']['published'] == 1
