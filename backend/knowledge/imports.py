"""Accept bounded PDF uploads and atomically replace raw materials."""

import unicodedata
import sqlite3
from pathlib import Path
from python_multipart.multipart import parse_options_header

from fastapi import APIRouter, File, Form, HTTPException, UploadFile, Request
from fastapi.routing import APIRoute
from starlette.formparsers import MultiPartException
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.concurrency import run_in_threadpool

from backend.knowledge.access import database
from backend.knowledge.pdf import import_pdfs
from backend.knowledge.materials import merge_topics
from backend.knowledge.store import ImportConflict, replace_all

MAX_FILES = 20
MAX_BYTES = 50 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_BYTES + 1024 * 1024


class UploadRoute(APIRoute):
    """Bound multipart parsing before FastAPI resolves upload parameters."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request: Request):
            received = 0
            if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
                raise HTTPException(415, "请使用 multipart/form-data 上传 PDF")
            _, options = parse_options_header(request.headers["content-type"])
            boundary = options.get(b"boundary")
            if not boundary or len(boundary) > 200:
                raise HTTPException(400, "上传表单格式无效")
            terminal = b"\r\n--" + boundary + b"--"
            tail = b""
            original_receive = request.receive

            async def receive():
                nonlocal received, tail
                message = await original_receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > MAX_REQUEST_BYTES:
                        raise MultiPartException("Too many upload bytes")
                    tail_size = len(terminal) + 2
                    tail = (tail + message.get("body", b"")[-tail_size:])[-tail_size:]
                    if not message.get("more_body", False):
                        if not (tail.endswith(terminal) or tail.endswith(terminal + b"\r\n")):
                            raise MultiPartException("Incomplete multipart body")
                return message

            bounded_request = Request(request.scope, receive=receive)
            try:
                # The context owns temporary files even when validation fails.
                async with bounded_request.form(max_files=MAX_FILES, max_fields=1) as form:
                    for name, value in form.multi_items():
                        if (name not in {"files", "replace"}
                                or (name == "files" and not isinstance(value, StarletteUploadFile))
                                or (name == "replace" and isinstance(value, StarletteUploadFile))):
                            raise HTTPException(422, "上传表单字段无效")
                    return await handler(bounded_request)
            except StarletteHTTPException as exc:
                if exc.status_code == 400 and str(exc.detail).startswith("Too many "):
                    raise HTTPException(413, "上传表单超过限制") from exc
                if exc.status_code == 400:
                    raise HTTPException(400, "上传表单格式无效") from exc
                raise

        return bounded


router = APIRouter(prefix="/api/knowledge", tags=["knowledge"], route_class=UploadRoute)


@router.post("/imports")
async def import_materials(files: list[UploadFile] = File(...), replace: bool = Form(False)) -> dict:
    """Parse every upload before committing the complete replacement batch."""
    from backend.knowledge.jobs import recover_jobs

    path = database()
    await run_in_threadpool(recover_jobs, path)

    def validate(rows):
        try:
            merge_topics(rows, path)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise ImportConflict("导入结果与人工归并映射不兼容，请先迁移映射") from exc

    try:
        if not files or len(files) > MAX_FILES:
            raise HTTPException(422, "请上传 1 至 20 个 PDF 文件")
        names = set()
        sources = []
        total = 0
        for upload in files:
            name = unicodedata.normalize("NFC", upload.filename or "")
            if (not name or len(name) > 255 or '/' in name or '\\' in name
                    or any(ord(char) < 32 for char in name) or Path(name).suffix.lower() != '.pdf'
                    or name in names):
                raise HTTPException(422, "PDF 文件名无效或重复")
            names.add(name)
            total += upload.size or 0
            if total > MAX_BYTES:
                raise HTTPException(413, "上传文件总大小不能超过 50 MiB")
            if await upload.read(5) != b'%PDF-':
                raise HTTPException(422, "上传内容必须是 PDF")
            await upload.seek(0)
            sources.append((name, upload.file))
        count = await run_in_threadpool(
            import_pdfs, sources,
            lambda rows: replace_all(path, rows, allow_replace=replace, validate=validate),
        )
        return {"imported": count}
    except ImportConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except HTTPException:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(500, "知识库读写失败") from exc
    except Exception as exc:
        raise HTTPException(422, "PDF 导入失败，请检查文件内容") from exc
