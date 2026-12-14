"""为业务调用添加可选的 OTLP 追踪。函数用 @traced(name)，局部操作用 with span(name)。"""

import inspect
import json
import logging
from contextlib import contextmanager
from functools import wraps
from urllib.parse import urlsplit

import requests

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.trace import Status, StatusCode

from backend.config import settings

logger = logging.getLogger('interview_workbench')
_provider: TracerProvider | None = None


def setup_tracing() -> None:
    global _provider
    if _provider or not settings.phoenix_enabled:
        return
    try:
        provider = TracerProvider(resource=Resource.create({
            'service.name': 'interview-workbench', 'openinference.project.name': 'interview-workbench',
        }))
        session = requests.Session()
        if urlsplit(settings.phoenix_endpoint).hostname in {'localhost', '127.0.0.1', '::1'}:
            session.trust_env = False
        exporter = OTLPSpanExporter(endpoint=settings.phoenix_endpoint, timeout=2, session=session)
        provider.add_span_processor(BatchSpanProcessor(exporter, max_queue_size=512, max_export_batch_size=64))
        _provider = provider
        logger.info('Phoenix tracing enabled project=interview-workbench')
    except Exception as exc:
        logger.warning('Phoenix tracing unavailable exception_type=%s', type(exc).__name__)


def shutdown_tracing() -> None:
    global _provider
    provider, _provider = _provider, None
    if provider:
        provider.shutdown()


def safe_json(value, secret: str = '') -> str:
    """序列化并遮盖配置中的密钥和传入的 secret，正文仍可能含有个人信息。"""
    content = json.dumps(value, ensure_ascii=False)
    for key in (secret, settings.openai_api_key, settings.phoenix_registry_key):
        if key:
            content = content.replace(json.dumps(key, ensure_ascii=False)[1:-1], '[REDACTED]')
    return content


@contextmanager
def span(name: str, kind: str = 'CHAIN', attributes: dict | None = None):
    if not _provider:
        yield trace.INVALID_SPAN
        return
    tracer = _provider.get_tracer('interview-workbench')
    with tracer.start_as_current_span(name, record_exception=False, set_status_on_exception=False) as current:
        current.set_attribute('openinference.span.kind', kind)
        for key, value in (attributes or {}).items():
            if value is not None:
                current.set_attribute(key, value)
        try:
            yield current
        except Exception as exc:
            current.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            current.set_attribute('error.type', type(exc).__name__)
            raise


def mark_failure(category: str, artifact_id: str | None = None) -> None:
    """在当前追踪中记录错误类别，可用 artifact_id 关联本地诊断文件。"""
    current = trace.get_current_span()
    current.set_status(Status(StatusCode.ERROR, category))
    if artifact_id:
        current.add_event('llm.failure', {'artifact_id': artifact_id, 'category': category})


def current_trace_ids() -> dict:
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return {}
    return {'trace_id': format(context.trace_id, '032x'), 'span_id': format(context.span_id, '016x')}


def traced(name: str):
    def decorate(func):
        signature = inspect.signature(func)
        @wraps(func)
        def wrapped(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            attrs = {f'interview.{key}': value for key, value in bound.arguments.items()
                     if key in {'session_id', 'request_id', 'plan_id', 'resume_id', 'name'}}
            if 'session_id' in bound.arguments:
                attrs['session.id'] = bound.arguments['session_id']
            with span(name, attributes=attrs):
                return func(*args, **kwargs)
        return wrapped
    return decorate
