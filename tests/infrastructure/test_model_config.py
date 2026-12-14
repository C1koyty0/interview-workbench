"""验证模型配置和密钥的本地保存与加载。"""

import os

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend import api
from backend.llm import structured_output as structured_output
from backend.api import app
from backend.config import settings
from backend.db import Base
from backend.model_config import credential_path, load_credential


def test_web_model_credential_is_persisted_without_echo(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'settings-test.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(api, "SessionLocal", sessionmaker(engine))
    old_key = settings.openai_api_key
    old_base = settings.openai_base_url
    old_model = settings.openai_model
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    try:
        with TestClient(app) as client:
            response = client.patch("/api/settings", json={
                "base_url": "https://example.com/v1", "model": "compatible-model",
                "auth_key": "test-credential",
            })
            assert response.status_code == 200
            assert response.json()["api_key_configured"] is True
            assert "test-credential" not in response.text
            assert credential_path().exists()
            assert os.stat(credential_path()).st_mode & 0o777 == 0o600

            monkeypatch.setattr(settings, "openai_api_key", "")
            load_credential()
            assert settings.openai_api_key == "test-credential"

            monkeypatch.setattr(structured_output, "chat_json", lambda *_, **_kwargs: {"ok": True})
            assert client.post("/api/settings/test").json() == {"ok": True, "model": "compatible-model"}

            cleared = client.patch("/api/settings", json={
                "base_url": "https://example.com/v1", "model": "compatible-model", "clear_auth_key": True,
            })
            assert cleared.json()["api_key_configured"] is False
    finally:
        settings.openai_api_key = old_key
        settings.openai_base_url = old_base
        settings.openai_model = old_model


def test_project_environment_configures_model_and_database(monkeypatch, tmp_path):
    from backend.config import Settings

    monkeypatch.setenv('INTERVIEW_WORKBENCH_OPENAI_MODEL', 'synthetic-interview-model')
    monkeypatch.setenv('INTERVIEW_WORKBENCH_DATA_DIR', str(tmp_path))
    configured = Settings(_env_file=None)
    assert configured.openai_model == 'synthetic-interview-model'
    assert configured.data_dir == tmp_path
    assert configured.db_url == f"sqlite:///{(tmp_path / 'interviews.db').resolve()}"
