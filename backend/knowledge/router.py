"""Expose source inspection, publication, and auditable human decisions."""
import sqlite3
from contextlib import closing
from typing import Literal
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ConfigDict
from . import access, analysis, publication
from .tasks import TaskHistory
from backend.llm.transport import LLMConfig

router = APIRouter(prefix='/api/knowledge', tags=['knowledge'])


def _current(materials: list[dict], config: LLMConfig) -> list[dict]:
    try:
        return analysis.current(access.database(), config, materials)
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '知识候选数据读取失败') from None


@router.get('/materials')
def materials() -> list[dict]:
    return [{key: row[key] for key in ('id', 'name', 'domain', 'summary')} for row in access.rows()]


@router.get('/materials/{material_id}')
def material(material_id: str, review_model: str | None = None) -> dict:
    source = next((row for row in access.rows() if row['id'] == material_id), None)
    if source is None:
        raise HTTPException(404, '知识资料不存在')
    extract, reviewer = access.configs(review_model)
    candidates = _current([source], extract)
    candidate = candidates[0] if candidates else None
    try:
        reviewed = publication.reviewed(TaskHistory(access.database()), candidate, reviewer) if candidate else None
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '知识复核数据读取失败') from None
    return dict(material=source, candidate=candidate, review=reviewed)


@router.get('/published')
def published(review_model: str | None = None) -> list[dict]:
    extract, reviewer = access.configs(review_model)
    materials = access.rows()
    if not materials:
        return []
    try:
        return publication.published(access.database(), extract, reviewer, materials)
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '已发布知识读取失败') from None


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    claim_id: str = Field(min_length=1, max_length=256)
    decision: Literal['accept', 'reject', 'uncertain']
    reason: str = Field(min_length=1, max_length=4000)
    actor: str = Field(min_length=1, max_length=200)
    review_model: str | None = None


@router.post('/decisions')
def decide(body: Decision) -> dict:
    extract, reviewer = access.configs(body.review_model)
    path = access.database()
    if not path.exists():
        raise HTTPException(422, '当前没有可审核的候选')
    try:
        with closing(sqlite3.connect(path, timeout=30)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            return publication.decide(path, extract, reviewer, access.rows(), body.claim_id,
                                      body.decision, body.reason, actor=body.actor, connection=db)
    except ValueError:
        raise HTTPException(422, '人工决定无效：请确认当前候选、完整复核、有效引文及操作理由') from None
    except (TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '人工决定保存失败') from None


@router.get('/decisions')
def decisions(claim_id: str | None = None) -> list[dict]:
    try:
        return publication.history(access.database(), claim_id)
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '审核记录读取失败') from None
