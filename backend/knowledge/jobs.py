"""Persist processing requests while keeping credentials in worker memory only."""

import json
import logging
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from functools import wraps
from pathlib import Path
from threading import Lock, Thread
from typing import Iterator, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from backend.llm.transport import LLMConfig
from backend.tracing import span
from . import access
from .service import run
from .tasks import digest

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/api/knowledge', tags=['knowledge'])
_pending: dict[Path, set[str] | None] = {}
_pending_lock = Lock()


def recover_jobs(path: Path) -> None:
    """Retry abandoned terminal writes before admitting more work."""
    with _pending_lock:
        if path not in _pending:
            return
        ids = _pending[path]
        try:
            with connection(path) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_jobs'").fetchone():
                    del _pending[path]
                    return
                if ids is None:
                    db.execute("UPDATE knowledge_jobs SET state='interrupted',error='进程重启，任务已中断' WHERE state='running'")
                else:
                    for job_id in ids:
                        db.execute("UPDATE knowledge_jobs SET state='failed',error='知识加工失败' WHERE id=? AND state='running'", (job_id,))
        except sqlite3.Error:
            raise HTTPException(503, '知识任务恢复失败，请稍后重试') from None
        del _pending[path]


def fail_job(path: Path, job_id: str) -> None:
    with _pending_lock:
        if path not in _pending:
            _pending[path] = set()
        if _pending[path] is not None:
            _pending[path].add(job_id)
    try:
        recover_jobs(path)
    except HTTPException:
        logger.warning('knowledge_job_recovery_pending job_id=%s', job_id)


def database_errors(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except sqlite3.Error:
            raise HTTPException(503, '知识任务读写失败，请稍后重试') from None
    return wrapped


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


@contextmanager
def connection(path: Path, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        if initialize:
            db.execute('''CREATE TABLE IF NOT EXISTS knowledge_jobs(
                id TEXT PRIMARY KEY, state TEXT, snapshot TEXT, progress TEXT, error TEXT)''')
        yield db


def interrupt_jobs() -> None:
    """Mark abandoned requests without deleting stage caches or leases."""
    try:
        path = access.database()
    except HTTPException:
        return
    if not path.is_file():
        return
    with _pending_lock:
        _pending[path] = None
    try:
        recover_jobs(path)
    except HTTPException:
        logger.warning('knowledge_job_startup_recovery_pending')
        return


def worker(path: Path, job_id: str, configs: tuple[LLMConfig, LLMConfig], rows: list[dict], stage: str) -> None:
    counts = {}
    try:
        for index, row in enumerate(rows):
            with span('knowledge.job.material', attributes={'knowledge.job_id': job_id}):
                result = run(path, configs[0], [row], stage=stage, review_config=configs[1])
            for name, values in result.items():
                target = counts.setdefault(name, {})
                for key, value in values.items():
                    target[key] = target.get(key, 0) + value
            with connection(path) as db:
                updated = db.execute("UPDATE knowledge_jobs SET progress=? WHERE id=? AND state='running'",
                           (json.dumps(dict(completed=index + 1, total=len(rows), counts=counts)), job_id)).rowcount
                if not updated:
                    return
        failed = any(v.get(k, 0) for v in counts.values() for k in ('failed', 'discarded', 'skipped', 'missing_candidates'))
        with connection(path) as db:
            db.execute("UPDATE knowledge_jobs SET state=?,error=? WHERE id=? AND state='running'",
                       ('failed' if failed else 'succeeded', '部分资料加工失败或未完成，请查看进度后重试' if failed else None, job_id))
    except Exception:
        fail_job(path, job_id)


@router.post('/jobs', status_code=202)
@database_errors
def create_job(request: JobRequest) -> dict:
    path = access.database()
    recover_jobs(path)
    configs = access.configs(request.review_model)
    required = configs if request.stage in {'review', 'all'} else configs[:1]
    if any(not config.api_key for config in required):
        raise HTTPException(422, '请先配置模型密钥')
    if not path.is_file():
        raise HTTPException(422, '没有可加工的知识资料')
    with connection(path, initialize=True) as db:
        db.execute('BEGIN IMMEDIATE')
        rows = access.rows()
        if request.ids:
            mapping = {row['id']: row for row in rows}
            if set(request.ids) - mapping.keys():
                raise HTTPException(404, '知识资料不存在')
            rows = [mapping[key] for key in dict.fromkeys(request.ids)]
        if not rows:
            raise HTTPException(422, '没有可加工的知识资料')
        safe_configs = [{key: value for key, value in asdict(config).items() if key != 'api_key'} for config in configs]
        snapshot = digest(dict(rows=rows, stage=request.stage, configs=safe_configs))
        existing = db.execute("SELECT id FROM knowledge_jobs WHERE snapshot=? AND state='running'", (snapshot,)).fetchone()
        if existing:
            return {'id': existing[0], 'state': 'running'}
        if db.execute("SELECT 1 FROM knowledge_jobs WHERE state='running'").fetchone():
            raise HTTPException(409, '已有知识加工任务正在运行')
        job_id = uuid4().hex
        progress = json.dumps(dict(completed=0, total=len(rows), counts={}))
        db.execute('INSERT INTO knowledge_jobs VALUES(?,?,?,?,NULL)', (job_id, 'running', snapshot, progress))
    try:
        Thread(target=worker, args=(path, job_id, configs, rows, request.stage), daemon=True).start()
    except Exception:
        fail_job(path, job_id)
        raise HTTPException(500, '任务启动失败')
    return {'id': job_id, 'state': 'running'}


@router.get('/jobs/{job_id}')
@database_errors
def get_job(job_id: str) -> dict:
    path = access.database()
    if not path.is_file():
        raise HTTPException(404, '知识加工任务不存在')
    recover_jobs(path)
    with connection(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_jobs'").fetchone():
            raise HTTPException(404, '知识加工任务不存在')
        row = db.execute('SELECT state,progress,error FROM knowledge_jobs WHERE id=?', (job_id,)).fetchone()
    if row is None:
        raise HTTPException(404, '知识加工任务不存在')
    try:
        progress = json.loads(row[1])
        if not isinstance(progress, dict):
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(500, '知识任务进度数据损坏') from None
    return dict(id=job_id, state=row[0], progress=progress, error=row[2])
