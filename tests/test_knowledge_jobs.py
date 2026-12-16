from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.knowledge import jobs
from backend.llm.transport import LLMConfig


def test_job_persistence_and_deduplication(tmp_path, monkeypatch):
    path = tmp_path / 'knowledge.db'
    path.touch()
    config = LLMConfig(endpoint='https://invalid.example', api_key='secret', model='fake')
    monkeypatch.setattr(jobs.access, 'database', lambda: path)
    monkeypatch.setattr(jobs.access, 'configs', lambda model=None: (config, config))
    monkeypatch.setattr(jobs.access, 'rows', lambda: [dict(id='one', content='source')])
    class IdleThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr(jobs, 'Thread', IdleThread)
    app = FastAPI()
    app.include_router(jobs.router)
    client = TestClient(app)
    first = client.post('/api/knowledge/jobs', json={'all': True})
    assert first.status_code == 202
    second = client.post('/api/knowledge/jobs', json={'ids': ['one']})
    assert first.json()['id'] == second.json()['id']
    assert client.post('/api/knowledge/jobs', json={'all': True, 'stage': 'review'}).status_code == 409
    assert client.post('/api/knowledge/jobs', json={'all': True, 'ids': []}).status_code == 422
    assert b'secret' not in path.read_bytes()
    jobs.interrupt_jobs()
    assert client.get('/api/knowledge/jobs/' + first.json()['id']).json()['state'] == 'interrupted'
    assert client.post('/api/knowledge/jobs', json={'ids': ['missing']}).status_code == 404
    assert client.post('/api/knowledge/jobs', json={}).status_code == 422


def test_worker_failure_and_retry(tmp_path, monkeypatch):
    path = tmp_path / 'knowledge.db'
    with jobs.connection(path, initialize=True) as db:
        db.execute('INSERT INTO knowledge_jobs VALUES(?,?,?,?,NULL)', ('job', 'running', 'snapshot', '{}'))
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
    monkeypatch.setattr(jobs.access, 'database', lambda: path)
    jobs.interrupt_jobs()
    assert not path.exists()


def test_late_worker_cannot_overwrite_interruption(tmp_path, monkeypatch):
    path = tmp_path / 'knowledge.db'
    with jobs.connection(path, initialize=True) as db:
        db.execute('INSERT INTO knowledge_jobs VALUES(?,?,?,?,NULL)', ('job', 'interrupted', 'snapshot', '{}'))
    monkeypatch.setattr(jobs, 'run', lambda *args, **kwargs: {'extract': {'committed': 1}})
    jobs.worker(path, 'job', (None, None), [{'id': 'one'}], 'extract')
    with jobs.connection(path, initialize=True) as db:
        assert db.execute('SELECT state,progress FROM knowledge_jobs').fetchone() == ('interrupted', '{}')


def test_failed_terminal_write_recovers(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    import pytest
    from fastapi import HTTPException
    path = tmp_path / 'knowledge.db'
    with jobs.connection(path, initialize=True) as db:
        db.execute('INSERT INTO knowledge_jobs VALUES(?,?,?,?,NULL)', ('job', 'running', 'snapshot', '{}'))
    original = jobs.connection
    @contextmanager
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError('unavailable')
        yield
    monkeypatch.setattr(jobs, 'connection', unavailable)
    jobs.fail_job(path, 'job')
    with pytest.raises(HTTPException) as exc:
        jobs.recover_jobs(path)
    assert exc.value.status_code == 503
    monkeypatch.setattr(jobs, 'connection', original)
    jobs.recover_jobs(path)
    with jobs.connection(path) as db:
        assert db.execute('SELECT state FROM knowledge_jobs').fetchone()[0] == 'failed'
