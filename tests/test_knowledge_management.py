"""Verify online reads need no model credentials and decisions retain admission guards."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.config import settings
from backend.knowledge import router as knowledge_router


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'knowledge_db', tmp_path / 'knowledge.db')
    monkeypatch.setattr(settings, 'openai_api_key', '')
    app = FastAPI()
    app.include_router(knowledge_router.router)
    return TestClient(app)


def test_unconfigured_database(client, monkeypatch):
    monkeypatch.setattr(settings, 'knowledge_db', None)
    response = client.get('/api/knowledge/materials')
    assert response.status_code == 503
    assert '尚未配置' in response.json()['detail']['message']


def test_empty_read_without_credentials(client):
    assert client.get('/api/knowledge/materials').json() == []
    assert client.get('/api/knowledge/materials/missing').status_code == 404
    assert client.get('/api/knowledge/published').json() == []
    assert client.get('/api/knowledge/decisions').json() == []


def test_decision_cannot_bypass_review(client):
    response = client.post('/api/knowledge/decisions', json={
        'claim_id': 'missing', 'decision': 'accept', 'actor': 'tester', 'reason': 'checked',
    })
    assert response.status_code == 422
    assert client.get('/api/knowledge/decisions').json() == []


def test_broken_materials_hide_internal_errors(client, monkeypatch):
    def broken(path):
        raise ValueError('/private/secret/path')
    settings.knowledge_db.write_bytes(b'corrupt database')
    monkeypatch.setattr(knowledge_router, 'raw_library', broken)
    response = client.get('/api/knowledge/materials')
    assert response.status_code == 500
    assert '/private' not in response.text


def test_empty_reads_do_not_create_database(client):
    assert client.get('/api/knowledge/published').json() == []
    assert client.get('/api/knowledge/decisions').json() == []
    assert not settings.knowledge_db.exists()


def test_empty_existing_database_remains_empty(client):
    import sqlite3
    with sqlite3.connect(settings.knowledge_db):
        pass
    assert client.get('/api/knowledge/materials').json() == []
    assert client.get('/api/knowledge/published').json() == []
    assert client.get('/api/knowledge/decisions').json() == []
    with sqlite3.connect(settings.knowledge_db) as db:
        assert db.execute('SELECT name FROM sqlite_master').fetchall() == []


def test_corrupt_database_is_not_empty(client):
    settings.knowledge_db.write_bytes(b'broken sqlite')
    for route in ('materials', 'published', 'decisions'):
        assert client.get('/api/knowledge/' + route).status_code == 500


def test_unprocessed_material_reads_do_not_initialize_tasks(client):
    import sqlite3
    with sqlite3.connect(settings.knowledge_db) as db:
        db.execute('CREATE TABLE points(id TEXT, name TEXT, domain TEXT, summary TEXT, content TEXT, source TEXT, page_start INTEGER, page_end INTEGER)')
        db.execute('CREATE TABLE edits(id TEXT, name TEXT, domain TEXT, summary TEXT, hidden INTEGER)')
        db.execute("INSERT INTO points VALUES('one','name','domain','summary','body','file.pdf',1,1)")
    assert client.get('/api/knowledge/materials/one').json()['candidate'] is None
    assert client.get('/api/knowledge/published').json() == []
    with sqlite3.connect(settings.knowledge_db) as db:
        assert {row[0] for row in db.execute('SELECT name FROM sqlite_master')} == {'points', 'edits'}


def test_invalid_decision_does_not_create_storage(client):
    response = client.post('/api/knowledge/decisions', json={
        'claim_id': 'absent', 'decision': 'accept', 'actor': 'tester', 'reason': 'checked',
    })
    assert response.status_code == 422
    assert not settings.knowledge_db.exists()


def test_decision_locks_replacement_before_reading_current_materials(client, monkeypatch):
    import sqlite3
    with sqlite3.connect(settings.knowledge_db):
        pass
    observed = []

    def read_under_lock():
        with sqlite3.connect(settings.knowledge_db, timeout=0) as other:
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                other.execute('BEGIN IMMEDIATE')
        observed.append(True)
        return []

    from backend.knowledge import materials as material_service
    monkeypatch.setattr(material_service, 'raw_library', lambda path: read_under_lock())
    response = client.post('/api/knowledge/decisions', json={
        'claim_id': 'absent', 'decision': 'accept', 'actor': 'tester', 'reason': 'checked',
    })
    assert response.status_code == 422
    assert observed == [True]
    with sqlite3.connect(settings.knowledge_db) as db:
        assert db.execute('SELECT name FROM sqlite_master').fetchall() == []


def test_mapping_requires_initialized_materials(client):
    import json
    import sqlite3
    from backend.knowledge import store

    path = settings.knowledge_db
    path.with_suffix('.topics.json').write_text(json.dumps([
        dict(id='topic', name='Title', summary='Summary', domain='DB', sources=['absent'])
    ]))
    for route in ('materials', 'published'):
        assert client.get('/api/knowledge/' + route).json() == []
    assert not path.exists()
    with sqlite3.connect(path):
        pass
    assert client.get('/api/knowledge/materials').json() == []
    store.replace_all(path, [])
    assert client.get('/api/knowledge/materials').status_code == 500
    response = client.post('/api/knowledge/decisions', json={
        'claim_id': 'absent', 'decision': 'accept', 'actor': 'tester', 'reason': 'checked',
    })
    assert response.status_code == 500
