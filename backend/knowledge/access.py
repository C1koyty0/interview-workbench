"""Share configured knowledge storage and model contracts across online operations."""
from dataclasses import replace
from contextlib import closing
from pathlib import Path
import sqlite3

from fastapi import HTTPException
from backend.config import settings
from backend.llm.structured_output import configured_llm
from backend.llm.transport import LLMConfig
from . import raw_library


def database() -> Path:
    if settings.knowledge_db is None:
        raise HTTPException(503, '尚未配置知识库')
    return settings.knowledge_db


def configs(review_model: str | None = None) -> tuple[LLMConfig, LLMConfig]:
    config = configured_llm()
    if review_model is not None and not review_model.strip():
        raise HTTPException(422, '复核模型不能为空')
    return config, replace(config, model=review_model) if review_model else config


def rows() -> list[dict]:
    path = database()
    if not path.exists():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='points'").fetchone():
                return []
        return raw_library()
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        raise HTTPException(500, '知识资料读取失败，请检查资料库及主题配置') from None
