"""自动为测试配置临时数据库和离线提示词，单个用例无需手动加载。"""

import pytest


@pytest.fixture(autouse=True)
def offline_prompt_loader(monkeypatch, tmp_path):
    from backend.prompts import loader as prompt_loader
    from backend import db as database
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from importlib import import_module
    engine = create_engine(f"sqlite:///{tmp_path / 'application.db'}", connect_args={'check_same_thread': False})
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, 'engine', engine)
    monkeypatch.setattr(database, 'SessionLocal', sessions)
    for name in ('backend.api', 'backend.resumes', 'backend.interview.sessions', 'backend.interview.reviews', 'backend.interview.plans'):
        module = import_module(name)
        if hasattr(module, 'SessionLocal'):
            monkeypatch.setattr(module, 'SessionLocal', sessions)
    database.Base.metadata.create_all(engine)
    monkeypatch.setattr(prompt_loader.settings, 'planner_agent_enabled', False)
    monkeypatch.setattr(prompt_loader.settings, 'knowledge_db', None)
    monkeypatch.setattr(prompt_loader.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(prompt_loader.settings, 'phoenix_enabled', False)
    class Offline:
        def fetch(self, name, *, tag, version=None):
            from backend.prompts.contracts import PromptUnavailable
            raise PromptUnavailable('test_offline')
    monkeypatch.setattr(prompt_loader, 'get_loader', lambda: prompt_loader.PromptLoader(
        Offline(), 'tests', tmp_path / 'prompt-cache'))

    yield
    engine.dispose()
