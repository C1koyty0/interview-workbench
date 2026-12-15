"""验证新库建表和应用启动后的健康检查。"""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

from backend import db as database
from backend.api import app


def test_fresh_database_contains_only_interview_tables(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    monkeypatch.setattr(database, 'engine', engine)
    database.init_db()
    database.init_db()
    assert set(inspect(engine).get_table_names()) == {
        'app_settings', 'resume_versions', 'interview_plans',
        'interview_plan_requests', 'interview_sessions', 'profile_versions',
    }
    engine.dispose()


def test_app_starts_without_collection_and_serves_health():
    with TestClient(app) as client:
        assert client.get('/api/health').json() == {'status': 'ok'}
        assert set(client.get('/api/settings').json()) == {
            'model', 'base_url', 'api_key_configured',
        }
    paths = set(app.openapi()['paths'])
    assert not any(path.startswith(prefix) for path in paths for prefix in (
        '/api/platforms', '/api/jobs', '/api/questions', '/api/practice',
        '/api/documents', '/api/overview', '/api/maintenance',
    ))
