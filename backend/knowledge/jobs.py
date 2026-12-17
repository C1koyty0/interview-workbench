"""Persist processing requests while keeping credentials in worker memory only."""

import json
import logging
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from functools import lru_cache, wraps
from pathlib import Path
from threading import Lock, Thread
from typing import Iterator
from uuid import uuid4

from backend.llm.transport import LLMConfig
from backend.tracing import span
from . import materials
from .service import run
from .tasks import digest

logger = logging.getLogger(__name__)

_pending: dict[Path, set[str] | None] = {}
_pending_lock = Lock()


class BatchConflict(Exception):
    pass


class UnknownMaterial(Exception):
    pass


class EmptySelection(Exception):
    pass


class UnknownJob(Exception):
    pass


class JobError(Exception):
    """Report a batch failure with a safe user-facing message."""


class JobStorageError(JobError):
    pass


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
                    db.execute("UPDATE knowledge_jobs SET state='interrupted',error='进程重启，加工批次已中断' WHERE state='running'")
                else:
                    for job_id in ids:
                        db.execute("UPDATE knowledge_jobs SET state='failed',error='加工批次失败' WHERE id=? AND state='running'", (job_id,))
        except sqlite3.Error:
            raise JobStorageError('加工批次恢复失败，请稍后重试') from None
        del _pending[path]


def fail_job(path: Path, job_id: str) -> None:
    with _pending_lock:
        if path not in _pending:
            _pending[path] = set()
        if _pending[path] is not None:
            _pending[path].add(job_id)
    try:
        recover_jobs(path)
    except JobStorageError:
        logger.warning('knowledge_job_recovery_pending job_id=%s', job_id)


def database_errors(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except sqlite3.Error:
            raise JobStorageError('加工批次读写失败，请稍后重试') from None
    return wrapped


@contextmanager
def connection(path: Path, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        if initialize:
            db.execute("BEGIN IMMEDIATE")
            db.execute('''CREATE TABLE IF NOT EXISTS knowledge_jobs(
                id TEXT PRIMARY KEY, state TEXT, snapshot TEXT, progress TEXT, error TEXT,
                created TEXT, stage TEXT)''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(knowledge_jobs)')}
            for column in ('created', 'stage'):
                if column not in columns:
                    db.execute(f'ALTER TABLE knowledge_jobs ADD COLUMN {column} TEXT')

        yield db


@lru_cache(maxsize=1)
def _initialize_jobs(path: Path, device: int, inode: int) -> None:
    """Cache only committed initialization, scoped to the database file identity."""
    with connection(path, initialize=True):
        pass


def interrupt_jobs(path: Path | None) -> None:
    """Mark abandoned batches without deleting stage caches or leases."""
    if path is None or not path.is_file():
        return
    with _pending_lock:
        _pending[path] = None
    try:
        recover_jobs(path)
    except JobStorageError:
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


@database_errors
def create_job(path: Path, configs: tuple[LLMConfig, LLMConfig], ids: list[str] | None,
               stage: str) -> dict:
    """Freeze materials under the import write lock and start a batch."""
    if stage not in {'extract', 'review', 'all'}:
        raise ValueError('unknown stage')
    if ids == []:
        raise EmptySelection()
    recover_jobs(path)
    try:
        stat = path.stat()
    except FileNotFoundError:
        raise EmptySelection() from None
    except OSError:
        raise JobStorageError('加工批次读写失败，请稍后重试') from None
    _initialize_jobs(path, stat.st_dev, stat.st_ino)
    with connection(path) as db:
        db.execute('BEGIN IMMEDIATE')
        rows = materials.raw_library(path)
        if ids:
            mapping = {row['id']: row for row in rows}
            if set(ids) - mapping.keys():
                raise UnknownMaterial()
            rows = [mapping[key] for key in dict.fromkeys(ids)]
        if not rows:
            raise EmptySelection()
        safe_configs = [{key: value for key, value in asdict(config).items() if key != 'api_key'} for config in configs]
        snapshot = digest(dict(rows=rows, stage=stage, configs=safe_configs))
        existing = db.execute("SELECT id FROM knowledge_jobs WHERE snapshot=? AND state='running'", (snapshot,)).fetchone()
        if existing:
            return {'id': existing[0], 'state': 'running'}
        if db.execute("SELECT 1 FROM knowledge_jobs WHERE state='running'").fetchone():
            raise BatchConflict()
        job_id = uuid4().hex
        progress = json.dumps(dict(completed=0, total=len(rows), counts={}))
        db.execute('''INSERT INTO knowledge_jobs(id,state,snapshot,progress,error,created,stage)
                      VALUES(?,?,?,?,NULL,?,?)''',
                   (job_id, 'running', snapshot, progress, datetime.now(timezone.utc).isoformat(), stage))
    try:
        Thread(target=worker, args=(path, job_id, configs, rows, stage), daemon=True).start()
    except Exception:
        fail_job(path, job_id)
        raise JobError('加工批次启动失败') from None
    return {'id': job_id, 'state': 'running'}


@database_errors
def get_job(path: Path, job_id: str) -> dict:
    if not path.is_file():
        raise UnknownJob()
    recover_jobs(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_jobs'").fetchone():
            raise UnknownJob()
        row = db.execute(f'SELECT {_read_columns(db)} FROM knowledge_jobs WHERE id=?', (job_id,)).fetchone()
    if row is None:
        raise UnknownJob()
    result = _describe_job(row)
    if result['progress'] is None:
        raise JobError('加工批次进度数据损坏')
    return result


def _read_columns(db: sqlite3.Connection) -> str:
    """Project legacy metadata as null without migrating a read."""
    columns = {row[1] for row in db.execute('PRAGMA table_info(knowledge_jobs)')}
    return 'id,state,progress,error,' + ','.join(
        name if name in columns else f'NULL AS {name}' for name in ('stage', 'created'))


def _describe_job(row: tuple) -> dict:
    def invalid_constant(value: str) -> None:
        raise ValueError('invalid JSON constant')

    error = row[3]
    try:
        progress = json.loads(row[2], parse_constant=invalid_constant)
        if (not isinstance(progress, dict) or set(progress) != {'completed', 'total', 'counts'}
                or type(progress['completed']) is not int or type(progress['total']) is not int
                or not isinstance(progress['counts'], dict)
                or any(not isinstance(counts, dict) or any(type(value) is not int for value in counts.values())
                       for counts in progress['counts'].values())):
            raise ValueError()
    except (ValueError, TypeError, RecursionError):
        progress = None
        error = '加工批次进度数据损坏' + (f'；{error}' if error else '')
    return dict(id=row[0], state=row[1], progress=progress, error=error, stage=row[4], created=row[5])


@database_errors
def list_jobs(path: Path) -> list[dict]:
    """List recent batches without initializing an absent or legacy store."""
    if not path.is_file():
        return []
    recover_jobs(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_jobs'").fetchone():
            return []
        rows = db.execute(f'''SELECT {_read_columns(db)} FROM knowledge_jobs
                              ORDER BY created DESC, rowid DESC LIMIT 20''').fetchall()
    return [_describe_job(row) for row in rows]
