"""管理简历上传、版本去重和分析。上传依次调用 parse_resume、reserve_resume，再为新版本调度 process_resume。"""

from itertools import chain
import hashlib
import logging
import re
import unicodedata
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, File, HTTPException, UploadFile
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, update
from starlette.concurrency import run_in_threadpool

from backend.config import settings
from backend.db import SessionLocal
from backend.document_parser import DocumentParseError, read_document_bytes
from backend.prompts.loader import freeze_bundle, prompt_arguments, published
from backend.llm.structured_output import chat_json
from backend.models import ResumeVersion
from backend.tracing import traced

logger = logging.getLogger("interview_workbench")
router = APIRouter(prefix="/api/resumes", tags=["resumes"])
MAX_RESUME_BYTES = 10 * 1024 * 1024
MAX_RESUME_CHARS = 60000


class ResumeHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head", "template", "noscript"}:
            self.hidden.append(tag)
        if not self.hidden and tag in {"p", "div", "section", "article", "li", "br", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag in {"p", "div", "section", "article", "li", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def parse_resume(filename: str, content: bytes) -> str:
    """从上传内容提取并校验正文，返回用于去重和分析的文本。"""
    suffix = PurePosixPath(filename).suffix.lower()
    try:
        if suffix == ".pdf":
            text = read_document_bytes(filename, content)
        elif suffix in {".md", ".html"}:
            text = content.decode("utf-8-sig")
            if suffix == ".html":
                parser = ResumeHTMLParser()
                parser.feed(text)
                parser.close()
                text = "".join(parser.parts)
        else:
            raise DocumentParseError("请上传 PDF、MD 或 HTML 格式的简历")
    except DocumentParseError:
        raise
    except UnicodeDecodeError as exc:
        raise DocumentParseError("MD / HTML 简历需要使用 UTF-8 编码") from exc
    except Exception as exc:
        raise DocumentParseError("简历解析失败，请检查文件是否损坏或加密；扫描版 PDF 请先 OCR") from exc
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(re.sub(r"[^\S\n]+", " ", line).strip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 20:
        raise DocumentParseError("简历可提取的文本不足 20 个字符，请检查内容；扫描版 PDF 请先 OCR")
    if len(text) > MAX_RESUME_CHARS:
        raise DocumentParseError("简历文本超过 60,000 字符，请精简后上传")
    return text


class DeepDivePoint(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    evidence: str = Field(min_length=4, max_length=500)
    reason: str = Field(min_length=1, max_length=1000)
    priority: Literal["high", "medium", "low"]
    directions: list[str] = Field(min_length=1, max_length=6)


class ResumeAnalysis(BaseModel):
    summary: str = Field(min_length=1, max_length=2000)
    points: list[DeepDivePoint] = Field(min_length=1, max_length=15)


RESUME_SYSTEM = published('resume-deep-dive').messages[0].content


class ResumeImprovement(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    issue: str = Field(min_length=1, max_length=1000)
    suggestion: str = Field(min_length=1, max_length=2000)
    example: str = Field(min_length=1, max_length=2000)


class ResumeOptimization(BaseModel):
    summary: str = Field(min_length=1, max_length=2000)
    improvements: list[ResumeImprovement] = Field(max_length=15)


OPTIMIZATION_SYSTEM = published('resume-optimization').messages[0].content


def analyze_part(kind: str, content: str, bundle: dict | None = None) -> dict:
    """按 kind 执行单项分析并校验模型输出，传入 bundle 可复用已冻结的提示词。"""
    bundle = bundle or freeze_bundle('resume-deep-dive' if kind == 'deep_dive' else 'resume-optimization')
    data = chat_json(*prompt_arguments(bundle, {'body': content}), max_tokens=8000, prompt_bundle=bundle)
    if kind == "optimization":
        return ResumeOptimization.model_validate(data).model_dump()
    result = ResumeAnalysis.model_validate(data)
    if any(point.evidence not in content for point in result.points):
        raise ValueError("分析证据与简历正文不符")
    if any(not direction.strip() for point in result.points for direction in point.directions):
        raise ValueError("追问方向不能为空")
    return result.model_dump()


def analysis_error(exc: Exception) -> str:
    if isinstance(exc, DocumentParseError):
        return str(exc)
    if isinstance(exc, httpx.TimeoutException):
        return "模型请求超时，请稍后重试"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        reason = {401: "模型密钥无效", 403: "模型访问被拒绝", 429: "模型请求受限或额度不足"}.get(status, "模型服务请求失败")
        return f"{reason}（HTTP {status}），请检查设置后重试"
    if isinstance(exc, httpx.RequestError):
        return "无法连接模型服务，请检查模型地址和网络后重试"
    if isinstance(exc, (ValidationError, ValueError)):
        return "模型分析格式或原文证据校验失败，请重试"
    return "简历分析失败，请检查模型配置后重试"


# 后台按版本 ID 执行分析，分别记录深挖和优化建议的结果与错误。
@traced('process_resume')
def process_resume(resume_id: int) -> None:
    with SessionLocal.begin() as db:
        resume = db.get(ResumeVersion, resume_id)
        if resume is None or resume.status != "queued":
            return
        # Claim the task atomically even if the worker is invoked twice.
        claimed = db.execute(update(ResumeVersion).where(
            ResumeVersion.id == resume_id, ResumeVersion.status == "queued",
        ).values(status="running", model=settings.openai_model)).rowcount
        if not claimed:
            return
        content = resume.content
        saved = dict(resume.analysis or {})
        bundles = dict(resume.prompt_snapshots or {})
    # Preserve a successful branch when only the other branch needs retrying.
    pending = [kind for kind in ("deep_dive", "optimization")
               if not (saved.get("points") if kind == "deep_dive" else saved.get("optimization"))]
    errors = []
    load_errors = {}
    if settings.openai_api_key:
        for kind in pending:
            try:
                if kind not in bundles:
                    bundles[kind] = freeze_bundle('resume-deep-dive' if kind == 'deep_dive' else 'resume-optimization')
            except Exception as exc:
                load_errors[kind] = exc
        with SessionLocal.begin() as db:
            db.get(ResumeVersion, resume_id).prompt_snapshots = bundles
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {kind: pool.submit(copy_context().run, analyze_part, kind, content, bundles[kind]) for kind in pending if kind not in load_errors} if settings.openai_api_key else {}
        branches = {future: kind for kind, future in futures.items()}
        completed = chain(((branches[future], future) for future in as_completed(branches)),
                          ((kind, None) for kind in pending if kind not in futures))
        for kind, future in completed:
            try:
                if not settings.openai_api_key:
                    raise DocumentParseError("请先在设置页配置模型和密钥，再重试分析")
                if kind in load_errors:
                    raise load_errors[kind]
                result = future.result()
                if kind == "deep_dive":
                    saved.update(result)
                else:
                    saved["optimization"] = result
                saved.pop(kind + "_error", None)
            except Exception as exc:
                message = analysis_error(exc)
                saved[kind + "_error"] = message
                errors.append(("简历深挖" if kind == "deep_dive" else "优化建议") + "：" + message)
            with SessionLocal.begin() as db:
                db.get(ResumeVersion, resume_id).analysis = dict(saved)
    with SessionLocal.begin() as db:
        resume = db.get(ResumeVersion, resume_id)
        resume.status = "failed" if errors else "complete"
        resume.error = "；".join(errors) or None
        resume.analysis = saved
        resume.analysis_schema_version = 2
        resume.completed_at = datetime.now(timezone.utc)


def validated_deep_dive(resume: ResumeVersion) -> dict:
    """校验简历的深挖结果，供生成面试计划时使用。"""
    analysis = resume.analysis
    if not isinstance(analysis, dict) or analysis.get('deep_dive_error'):
        raise ValueError('请先完成简历深挖分析，再生成面试计划')
    try:
        result = ResumeAnalysis.model_validate(analysis, strict=True).model_dump()
        strings = [result['summary']]
        for point in result['points']:
            if point['evidence'] not in resume.content:
                raise ValueError('invalid evidence')
            strings.extend([point['title'], point['reason'], *point['directions']])
        if any(not value.strip() for value in strings):
            raise ValueError('blank field')
        return result
    except (ValidationError, ValueError, TypeError):
        raise ValueError('简历深挖分析不完整或原文证据无效，请先重新生成/重试分析') from None


def resume_out(resume: ResumeVersion, *, detail: bool = False) -> dict:
    result = {key: getattr(resume, key) for key in (
        "id", "filename", "content_hash", "status", "error", "model",
        "analysis_schema_version", "created_at", "completed_at",
    )}
    try:
        validated_deep_dive(resume)
        result['interview_eligible'] = True
    except ValueError:
        result['interview_eligible'] = False
    if detail:
        result.update(content=resume.content, analysis=resume.analysis)
    return result


def reserve_resume(filename: str, content: str) -> tuple[dict, bool]:
    """按正文哈希查重，返回简历详情和是否复用。仅未复用时需要启动分析。"""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        resume = db.scalar(select(ResumeVersion).where(ResumeVersion.content_hash == digest))
        reused = resume is not None
        if resume is None:
            resume = ResumeVersion(filename=filename, content=content, content_hash=digest, status="queued")
            db.add(resume)
            db.flush()
        return resume_out(resume, detail=True), reused


@router.post("/upload", status_code=202)
async def upload_resume(background: BackgroundTasks, file: UploadFile = File(...)):
    try:
        filename = PurePosixPath((file.filename or "").replace("\\", "/")).name[:200]
        if PurePosixPath(filename).suffix.lower() not in {".pdf", ".md", ".html"}:
            raise HTTPException(422, "请上传 PDF、MD 或 HTML 格式的简历")
        content = bytearray()
        while chunk := await file.read(1024 * 1024):
            content.extend(chunk)
            if len(content) > MAX_RESUME_BYTES:
                raise HTTPException(413, "简历文件不能超过 10MB")
        try:
            text = await run_in_threadpool(parse_resume, filename, bytes(content))
        except DocumentParseError as exc:
            raise HTTPException(422, str(exc)) from exc
        result, reused = await run_in_threadpool(reserve_resume, filename, text)
        if not reused:
            background.add_task(process_resume, result["id"])
        return {"resume": result, "reused": reused}
    finally:
        await file.close()


@router.get("")
def list_resumes():
    with SessionLocal() as db:
        return [resume_out(item) for item in db.scalars(select(ResumeVersion).order_by(ResumeVersion.id.desc()))]


@router.get("/{resume_id}")
def get_resume(resume_id: int):
    with SessionLocal() as db:
        resume = db.get(ResumeVersion, resume_id)
        if resume is None:
            raise HTTPException(404, "简历版本不存在")
        return resume_out(resume, detail=True)


# 重试失败的分析，或为已完成的旧版本补充优化建议。
@router.post("/{resume_id}/retry", status_code=202)
def retry_resume(resume_id: int, background: BackgroundTasks):
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        resume = db.get(ResumeVersion, resume_id)
        if resume is None:
            raise HTTPException(404, "简历版本不存在")
        if resume.status != "failed" and not (resume.status == "complete" and not (resume.analysis or {}).get("optimization")):
            raise HTTPException(409, "仅失败或尚未生成优化建议的分析可以重试")
        resume.status = "queued"
        resume.error = None
        resume.completed_at = None
        result = resume_out(resume, detail=True)
    background.add_task(process_resume, resume_id)
    return result


# 为已有版本重新发起分析，排队或运行中的版本不能重复提交。
@router.post('/{resume_id}/reanalyze', status_code=202)
def reanalyze_resume(resume_id: int, background: BackgroundTasks):
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        resume = db.get(ResumeVersion, resume_id)
        if resume is None:
            raise HTTPException(404, '简历版本不存在')
        if resume.status in {'queued', 'running'}:
            raise HTTPException(409, '简历正在分析，请等待完成')
        resume.analysis = None
        resume.prompt_snapshots = None
        resume.status, resume.error, resume.model, resume.completed_at = 'queued', None, None, None
        result = resume_out(resume, detail=True)
    background.add_task(process_resume, resume_id)
    return result
