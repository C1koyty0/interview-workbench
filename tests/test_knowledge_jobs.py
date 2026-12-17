from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.knowledge import jobs, router as knowledge_router
from backend.config import settings
from backend.llm.transport import LLMConfig


def test_job_persistence_and_deduplication(tmp_path, monkeypatch):
    path = tmp_path / 'knowledge.db'
    path.touch()
    config = LLMConfig(endpoint='https://invalid.example', api_key='secret', model='fake')
    monkeypatch.setattr(settings, 'knowledge_db', path)
    monkeypatch.setattr(knowledge_router, 'configured_llm', lambda: config)
    monkeypatch.setattr(jobs.materials, 'raw_library', lambda path: [dict(id='one', content='source')])
    class IdleThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr(jobs, 'Thread', IdleThread)
    app = FastAPI()
    app.include_router(knowledge_router.router)
    client = TestClient(app)
    statements = []
    connect = jobs.sqlite3.connect

    def traced_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(jobs.sqlite3, 'connect', traced_connect)
    first = client.post('/api/knowledge/jobs', json={'all': True})
    assert first.status_code == 202
    second = client.post('/api/knowledge/jobs', json={'ids': ['one']})
    assert first.json()['id'] == second.json()['id']
    assert client.post('/api/knowledge/jobs', json={'all': True, 'stage': 'review'}).status_code == 409
    assert client.post('/api/knowledge/jobs', json={'all': True, 'ids': []}).status_code == 422
    assert statements.count('PRAGMA table_info(knowledge_jobs)') == 1
    assert b'secret' not in path.read_bytes()
    jobs.interrupt_jobs(path)
    assert client.get('/api/knowledge/jobs/' + first.json()['id']).json()['state'] == 'interrupted'
    assert client.post('/api/knowledge/jobs', json={'ids': ['missing']}).status_code == 404
    assert client.post('/api/knowledge/jobs', json={}).status_code == 422
    path.rename(tmp_path / 'previous.db')
    path.touch()
    replacement = client.post('/api/knowledge/jobs', json={'all': True})
    assert replacement.status_code == 202
    assert replacement.json()['id'] != first.json()['id']


def test_worker_failure_and_retry(tmp_path, monkeypatch):
    path = tmp_path / 'knowledge.db'
    with jobs.connection(path, initialize=True) as db:
        db.execute('INSERT INTO knowledge_jobs(id,state,snapshot,progress,error) VALUES(?,?,?,?,NULL)', ('job', 'running', 'snapshot', '{}'))
    monkeypatch.setattr(jobs, 'run', lambda *args, **kwargs: {'review': {'failed': 1, 'published': 0}})
    jobs.worker(path, 'job', (None, None), [{'id': 'one'}], 'review')
    with jobs.connection(path, initialize=True) as db:
        state, progress = db.execute('SELECT state,progress FROM knowledge_jobs').fetchone()
    assert state == 'failed'
    assert '"completed": 1' in progress
    with jobs.connection(path, initialize=True) as db:
        db.execute("UPDATE knowledge_jobs SET state='running' WHERE id='job'")
    def fail(*args, **kwargs):
        raise RuntimeError('secret server body')
    monkeypatch.setattr(jobs, 'run', fail)
    jobs.worker(path, 'job', (None, None), [{'id': 'one'}], 'review')
    assert b'secret server body' not in path.read_bytes()


def test_recovery_does_not_create_database(tmp_path, monkeypatch):
    path = tmp_path / 'missing.db'
    monkeypatch.setattr(settings, 'knowledge_db', path)
    jobs.interrupt_jobs(path)
    assert not path.exists()


def test_late_worker_cannot_overwrite_interruption(tmp_path, monkeypatch):
    path = tmp_path / 'knowledge.db'
    with jobs.connection(path, initialize=True) as db:
        db.execute('INSERT INTO knowledge_jobs(id,state,snapshot,progress,error) VALUES(?,?,?,?,NULL)', ('job', 'interrupted', 'snapshot', '{}'))
    monkeypatch.setattr(jobs, 'run', lambda *args, **kwargs: {'extract': {'committed': 1}})
    jobs.worker(path, 'job', (None, None), [{'id': 'one'}], 'extract')
    with jobs.connection(path, initialize=True) as db:
        assert db.execute('SELECT state,progress FROM knowledge_jobs').fetchone() == ('interrupted', '{}')


def test_failed_terminal_write_recovers(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    import pytest
    path = tmp_path / 'knowledge.db'
    with jobs.connection(path, initialize=True) as db:
        db.execute('INSERT INTO knowledge_jobs(id,state,snapshot,progress,error) VALUES(?,?,?,?,NULL)', ('job', 'running', 'snapshot', '{}'))
    original = jobs.connection
    @contextmanager
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError('unavailable')
        yield
    monkeypatch.setattr(jobs, 'connection', unavailable)
    jobs.fail_job(path, 'job')
    with pytest.raises(jobs.JobStorageError):
        jobs.recover_jobs(path)
    monkeypatch.setattr(jobs, 'connection', original)
    jobs.recover_jobs(path)
    with jobs.connection(path) as db:
        assert db.execute('SELECT state FROM knowledge_jobs').fetchone()[0] == 'failed'


def test_batch_recovery_and_material_errors_are_safe(tmp_path, monkeypatch):
    path = tmp_path / 'knowledge.db'
    path.touch()
    monkeypatch.setattr(settings, 'knowledge_db', path)
    monkeypatch.setattr(settings, 'openai_api_key', 'synthetic')
    app = FastAPI()
    app.include_router(knowledge_router.router)
    client = TestClient(app)

    def broken_mapping(path):
        raise ValueError('private source')

    monkeypatch.setattr(jobs.materials, 'raw_library', broken_mapping)
    result = client.post('/api/knowledge/jobs', json={'all': True})
    assert result.status_code == 500
    assert 'private source' not in result.text

    def unavailable(path):
        raise jobs.JobStorageError('加工批次恢复失败，请稍后重试')

    monkeypatch.setattr(jobs, 'recover_jobs', unavailable)
    assert client.post('/api/knowledge/jobs', json={'all': True}).status_code == 503
    assert client.get('/api/knowledge/jobs/one').status_code == 503
    upload = client.post('/api/knowledge/imports', files={'files': ('x.pdf', b'%PDF-test')})
    assert upload.status_code == 503
