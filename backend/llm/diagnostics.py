"""将调用失败的诊断材料保存在本地，应用接口不提供文件访问。"""

import json
import logging
import os
import uuid
from dataclasses import asdict
from datetime import datetime, timezone

from backend.config import settings

logger = logging.getLogger('interview_workbench')


def record_failure(*, stage: str, request=None, response=None, error=None,
                   model: str | None = None, context: dict | None = None,
                   secrets: tuple[str, ...] = (), raw_response: str | None = None) -> str | None:
    """写入脱敏后的诊断材料并返回关联 ID，记录失败时返回 None。"""
    artifact_id = uuid.uuid4().hex
    payload = {
        'id': artifact_id, 'created_at': datetime.now(timezone.utc).isoformat(),
        'stage': stage, 'context': context or {}, 'model': model,
        'request': asdict(request) if request else None,
        'response': asdict(response) if response else None,
        'raw_response': raw_response, 'exception_type': type(error).__name__ if error else None,
        'category': getattr(error, 'category', None), 'http_status': getattr(error, 'status_code', None),
    }
    if request is not None and not request.capture_content:
        payload['request'] = {'parameters': request.parameters}
        payload['response'] = None
        payload['raw_response'] = None
    # Validation diagnostics identify fields/JSON positions without duplicating sensitive input.
    if isinstance(error, json.JSONDecodeError):
        payload['parse_error'] = {'message': error.msg, 'line': error.lineno, 'column': error.colno, 'position': error.pos}
    elif callable(getattr(error, 'errors', None)):
        payload['validation_errors'] = [{'location': list(e['loc']), 'type': e['type']} for e in error.errors()]
    try:
        secret_values = tuple(value for value in (*secrets, settings.openai_api_key, settings.phoenix_registry_key) if value)
        def redact(value):
            if isinstance(value, str):
                for secret in secret_values:
                    value = value.replace(secret, '[REDACTED]')
                return value
            if isinstance(value, dict):
                return {redact(key): redact(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [redact(item) for item in value]
            return value
        content = json.dumps(redact(payload), ensure_ascii=False, indent=2)
        directory = settings.data_dir / 'llm-failures'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / f'{artifact_id}.json'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(content)
        from backend.tracing import mark_failure
        mark_failure(stage, artifact_id)
        logger.warning('LLM failure saved artifact_id=%s stage=%s', artifact_id, stage)
        return artifact_id
    except Exception as exc:
        logger.error('LLM failure artifact save failed exception_type=%s', type(exc).__name__)
        return None
