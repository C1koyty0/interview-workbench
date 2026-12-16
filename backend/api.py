"""FastAPI 服务入口。用 uvicorn backend.api:app 启动，路由在本模块统一注册。"""

import logging
import sys
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db import SessionLocal, init_db
from backend.config import settings
from backend.models import AppSetting, ResumeVersion
from backend.tracing import setup_tracing, shutdown_tracing
from backend.model_config import load_credential, save_credential
from backend.resumes import router as resumes_router
from backend.interview.plans import interrupt_plans, router as interview_plans_router
from backend.interview.sessions import (
    interrupt_interviews, router as interviews_router, start_interview_worker, stop_interview_worker,
)

from backend.knowledge.router import router as knowledge_router
from backend.knowledge.imports import router as knowledge_imports_router
from backend.knowledge.jobs import router as knowledge_jobs_router, interrupt_jobs

logger = logging.getLogger("interview_workbench")
logger.setLevel(logging.INFO)
if not any(isinstance(handler, RotatingFileHandler) for handler in logger.handlers):
    file_handler = RotatingFileHandler(settings.data_dir / "interview-workbench.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(file_handler)
if not any(getattr(handler, 'interview_console', False) for handler in logger.handlers):
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.interview_console = True
    console_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(console_handler)


def get_db():
    with SessionLocal() as db:
        yield db


# 启动时初始化存储并处理上次中断的任务，退出时释放后台资源。
@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    load_credential()
    with SessionLocal.begin() as db:
        interrupt_plans(db)
        interrupt_interviews(db)
        for resume in db.scalars(select(ResumeVersion).where(ResumeVersion.status.in_(["queued", "running"]))):
            resume.status = "failed"
            resume.error = "服务中断，简历分析未完成，请重试"
            resume.completed_at = datetime.now(timezone.utc)
        for key in ("openai_base_url", "openai_model"):
            stored = db.get(AppSetting, key)
            if stored:
                setattr(settings, key, stored.value["value"])
    interrupt_jobs()
    setup_tracing()
    start_interview_worker()
    try:
        yield
    finally:
        stop_interview_worker()
        shutdown_tracing()


app = FastAPI(title="Interview Workbench", lifespan=lifespan)
app.include_router(knowledge_router)
app.include_router(knowledge_imports_router)
app.include_router(knowledge_jobs_router)
app.include_router(resumes_router)
app.include_router(interview_plans_router)
app.include_router(interviews_router)


# 面试请求只返回通用错误，避免在校验详情中回显回答。
@app.exception_handler(RequestValidationError)
async def validation_error_handler(request, exc: RequestValidationError):
    if request.url.path.startswith('/api/knowledge'):
        return JSONResponse({'detail': '知识管理请求格式无效，请检查必填字段及输入格式'}, status_code=422)
    if request.url.path.startswith('/api/interviews'):
        return JSONResponse({"detail": "面试请求格式无效，请检查输入长度和必填字段"}, status_code=422)
    logger.warning("请求参数校验失败 method=%s path=%s errors=%s", request.method, request.url.path, exc.errors())
    return JSONResponse({"detail": exc.errors()}, status_code=422)


async def check_origin(request, call_next):
    """检查请求来源，拒绝不符合本地访问规则的请求。"""
    origin = request.headers.get("origin")
    if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
        parsed = urlsplit(origin)
        if parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            return JSONResponse({"detail": "Local origin required"}, status_code=403)
    return await call_next(request)


app.middleware("http")(check_origin)


@app.get("/api/health")
def health():
    return {"status": "ok"}


class ModelSettingsInput(BaseModel):
    base_url: str = Field(min_length=10)
    model: str = Field(min_length=1)
    auth_key: str | None = None
    clear_auth_key: bool = False


@app.get("/api/settings")
def get_settings():
    return {
        "model": settings.openai_model,
        "base_url": settings.openai_base_url,
        "api_key_configured": bool(settings.openai_api_key),
    }


# 保存模型配置并更新当前进程使用的设置。
@app.patch("/api/settings")
def update_settings(data: ModelSettingsInput, db: Session = Depends(get_db)):
    parsed = urlsplit(data.base_url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise HTTPException(422, "Invalid OpenAI-compatible base URL")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise HTTPException(422, "Base URL must use HTTPS or local HTTP")
    if data.auth_key is not None and not data.auth_key.strip():
        raise HTTPException(422, "Auth key cannot be empty")
    if data.auth_key is not None and data.clear_auth_key:
        raise HTTPException(422, "Cannot set and clear auth key together")
    for key, value in (("openai_base_url", data.base_url), ("openai_model", data.model)):
        row = db.get(AppSetting, key)
        if row is None:
            row = AppSetting(key=key, value={"value": value})
            db.add(row)
        else:
            row.value = {"value": value}
        setattr(settings, key, value)
    db.commit()
    if data.auth_key is not None:
        save_credential(data.auth_key.strip())
    elif data.clear_auth_key:
        save_credential("")
    return get_settings()


@app.post("/api/settings/test")
def test_model_connection():
    from backend.llm.structured_output import chat_json

    try:
        from backend.prompts.loader import freeze_bundle, prompt_arguments
        bundle = freeze_bundle('model-connection-check')
        result = chat_json(*prompt_arguments(bundle), prompt_bundle=bundle)
        if result.get("ok") is not True:
            raise ValueError("Invalid JSON response")
    except Exception:
        raise HTTPException(502, "模型连接失败；请检查端点、模型和密钥") from None
    return {"ok": True, "model": settings.openai_model}


frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if frontend_dist.is_dir():
    app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")
