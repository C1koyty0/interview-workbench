"""Register the knowledge API and translate domain failures to HTTP responses."""
import sqlite3
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from starlette.concurrency import run_in_threadpool

from backend.config import settings
from backend.llm.structured_output import configured_llm
from backend.llm.transport import LLMConfig
from . import analysis, imports, jobs, publication, service
from .materials import MaterialReadError, raw_library
from .tasks import TaskHistory

router = APIRouter(prefix='/api/knowledge', tags=['knowledge'])


async def import_materials(files: list[UploadFile] = File(...), replace: bool = Form(False)) -> dict:
    path = database()
    try:
        await run_in_threadpool(jobs.recover_jobs, path)
        return await imports.import_materials(path, files, replace)
    except jobs.JobStorageError as exc:
        raise HTTPException(503, str(exc)) from None


router.add_api_route('/imports', import_materials, methods=['POST'], route_class_override=imports.UploadRoute)


def database() -> Path:
    if settings.knowledge_db is None:
        raise HTTPException(503, '尚未配置知识库', headers={'X-Knowledge-Error': 'unconfigured'})
    return settings.knowledge_db


def configs(review_model: str | None = None) -> tuple[LLMConfig, LLMConfig]:
    try:
        return service.configs(configured_llm(), review_model)
    except ValueError:
        raise HTTPException(422, '复核模型不能为空') from None


def rows() -> list[dict]:
    path = database()
    try:
        return raw_library(path)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        raise HTTPException(500, '知识资料读取失败，请检查资料库及主题配置') from None


def _current(materials: list[dict], config: LLMConfig) -> list[dict]:
    try:
        return analysis.current(database(), config, materials)
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '知识候选数据读取失败') from None


@router.get('/materials')
def materials(review_model: str | None = None) -> list[dict]:
    sources = rows()
    extract, reviewer = configs(review_model)
    current = _current(sources, extract)
    tasks = TaskHistory(database())
    result = []
    try:
        candidates = {candidate['source']['id']: candidate for candidate in current}
        if not sources:
            return []
        with publication.override_connection(database()) as db:
            for source in sources:
                candidate = candidates.get(source['id'])
                entries = publication.reviewed(tasks, candidate, reviewer) if candidate else None
                effective = publication.effective(database(), candidate, entries, reviewer, connection=db) if candidate else None
                status = dict(extracted=candidate is not None, reviewed=effective is not None,
                              claims=len(candidate['claims']) if candidate else 0,
                              accept=0, reject=0, uncertain=0, published=0)
                for entry in (effective or {}).values():
                    status[entry['decision']] += 1
                    status['published'] += int(entry['publishable'])
                result.append({**{key: source[key] for key in ('id', 'name', 'domain', 'summary')},
                               'status': status})
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '知识复核数据读取失败') from None
    return result


@router.get('/materials/{material_id}')
def material(material_id: str, review_model: str | None = None) -> dict:
    source = next((row for row in rows() if row['id'] == material_id), None)
    if source is None:
        raise HTTPException(404, '知识资料不存在')
    extract, reviewer = configs(review_model)
    candidates = _current([source], extract)
    candidate = candidates[0] if candidates else None
    try:
        reviewed = publication.reviewed(TaskHistory(database()), candidate, reviewer) if candidate else None
        effective = publication.effective(database(), candidate, reviewed, reviewer) if candidate else None
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '知识复核数据读取失败') from None
    return dict(material=source, candidate=candidate, review=reviewed, effective=effective)


@router.get('/published')
def published(review_model: str | None = None) -> list[dict]:
    extract, reviewer = configs(review_model)
    materials = rows()
    if not materials:
        return []
    try:
        return publication.published(database(), extract, reviewer, materials)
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
    extract, reviewer = configs(body.review_model)
    path = database()
    try:
        return publication.decide_current(path, extract, reviewer, body.claim_id,
                                          body.decision, body.reason, actor=body.actor)
    except MaterialReadError:
        raise HTTPException(500, '知识资料读取失败，请检查资料库及主题配置') from None
    except ValueError:
        raise HTTPException(422, '人工决定无效：请确认当前候选、完整复核、有效引文及操作理由') from None
    except (TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '人工决定保存失败') from None


@router.get('/decisions')
def decisions(claim_id: str | None = None) -> list[dict]:
    try:
        return publication.history(database(), claim_id)
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise HTTPException(500, '审核记录读取失败') from None


class JobRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ids: list[str] | None = None
    all: StrictBool = False
    stage: Literal['extract', 'review', 'all'] = 'extract'
    review_model: str | None = None

    @model_validator(mode='after')
    def selection(self):
        if (self.ids is not None and self.all) or (not self.ids and not self.all):
            raise ValueError('必须指定非空 ids 或 all=true')
        return self


@router.post('/jobs', status_code=202)
def create_job(body: JobRequest) -> dict:
    path = database()
    configured = configs(body.review_model)
    required = configured if body.stage in {'review', 'all'} else configured[:1]
    if any(not config.api_key for config in required):
        raise HTTPException(422, '请先配置模型密钥')
    try:
        return jobs.create_job(path, configured, body.ids, body.stage)
    except (ValueError, TypeError, KeyError, OSError):
        raise HTTPException(500, '知识资料读取失败，请检查资料库及主题配置') from None
    except jobs.BatchConflict:
        raise HTTPException(409, '已有加工批次正在运行') from None
    except jobs.UnknownMaterial:
        raise HTTPException(404, '知识资料不存在') from None
    except jobs.EmptySelection:
        raise HTTPException(422, '没有可加工的知识资料') from None
    except jobs.JobStorageError as exc:
        raise HTTPException(503, str(exc)) from None
    except jobs.JobError as exc:
        raise HTTPException(500, str(exc)) from None


@router.get('/jobs')
def list_jobs() -> list[dict]:
    try:
        return jobs.list_jobs(database())
    except jobs.JobStorageError as exc:
        raise HTTPException(503, str(exc)) from None
    except jobs.JobError as exc:
        raise HTTPException(500, str(exc)) from None


@router.get('/jobs/{job_id}')
def get_job(job_id: str) -> dict:
    try:
        return jobs.get_job(database(), job_id)
    except jobs.UnknownJob:
        raise HTTPException(404, '加工批次不存在') from None
    except jobs.JobStorageError as exc:
        raise HTTPException(503, str(exc)) from None
    except jobs.JobError as exc:
        raise HTTPException(500, str(exc)) from None
