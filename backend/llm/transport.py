"""发送兼容 OpenAI 的对话请求。调用 complete(config, request) 获取 ChatResponse。"""

import hashlib
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx


@dataclass(frozen=True)
class LLMConfig:
    endpoint: str
    api_key: str = field(repr=False)
    model: str = ""
    timeout: float = 120
    network_retries: int = 0
    max_retry_delay: float = 5

    def __post_init__(self):
        if type(self.network_retries) is not int or not 0 <= self.network_retries <= 2:
            raise ValueError("network_retries must be between 0 and 2")
        if not math.isfinite(self.timeout) or self.timeout <= 0 or not 0 <= self.max_retry_delay <= 60:
            raise ValueError("Invalid timeout or retry delay")


@dataclass(frozen=True)
class ChatRequest:
    messages: list[dict[str, Any]]
    parameters: dict[str, Any] = field(default_factory=dict)
    prompt_refs: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ChatResponse:
    message: dict[str, Any]
    finish_reason: str | None
    usage: dict[str, Any]
    model: str | None
    request_id: str | None

    @property
    def content(self) -> Any:
        return self.message.get("content")


class LLMError(RuntimeError):
    """Safe diagnostics only; upstream bodies, URLs and credentials are excluded."""

    def __init__(self, category: str, status_code: int | None = None):
        self.category = category
        self.status_code = status_code
        suffix = f" (HTTP {status_code})" if status_code is not None else ""
        super().__init__(f"模型通信失败：{category}{suffix}")


def _retry_delay(response: httpx.Response | None, attempt: int, maximum: float) -> float:
    if response is not None:
        value = response.headers.get("Retry-After")
        if value:
            try:
                seconds = float(value)
            except ValueError:
                try:
                    seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    seconds = 0
            if math.isfinite(seconds):
                return min(max(seconds, 0), maximum)
    return min(0.5 * 2 ** attempt, maximum)


def complete(config: LLMConfig, request: ChatRequest) -> ChatResponse:
    """按传入配置发送请求并处理重试，业务层负责校验回答内容。"""
    from backend.llm.diagnostics import record_failure
    from backend.tracing import span, safe_json

    with span('llm.chat', 'LLM', {'llm.model_name': config.model}) as current:
        current.set_attribute('input.mime_type', 'application/json')
        current.set_attribute('input.value', safe_json(request.messages, config.api_key))
        current.set_attribute('llm.invocation_parameters', safe_json(request.parameters, config.api_key))
        prompt = safe_json([m for m in request.messages if m.get('role') == 'system'], config.api_key)
        current.set_attribute('llm.prompt_content.hash', hashlib.sha256(prompt.encode()).hexdigest())
        if request.prompt_refs:
            current.set_attribute('prompt.references', safe_json(request.prompt_refs, config.api_key))
            primary = request.prompt_refs[0]
            for key in ('name', 'supplier', 'version', 'content_hash', 'source', 'selector'):
                value = primary.get(key)
                if value is not None:
                    current.set_attribute('prompt.' + key, value)
            current.set_attribute('llm.prompt_template.version', primary['version'])
        else:
            current.set_attribute('llm.prompt_template.version', 'legacy-unversioned')
        try:
            response = _complete(config, request)
        except LLMError as exc:
            record_failure(stage='transport', request=request, error=exc, model=config.model,
                           secrets=(config.api_key,))
            raise
        current.set_attribute('output.mime_type', 'application/json')
        current.set_attribute('output.value', safe_json(response.message, config.api_key))
        if response.finish_reason:
            current.set_attribute('llm.finish_reason', response.finish_reason)
        for key, attr in [('prompt_tokens', 'llm.token_count.prompt'), ('completion_tokens', 'llm.token_count.completion'),
                          ('total_tokens', 'llm.token_count.total'),
                          ('prompt_cache_hit_tokens', 'llm.token_count.prompt_cache_hit'),
                          ('prompt_cache_miss_tokens', 'llm.token_count.prompt_cache_miss')]:
            if type(response.usage.get(key)) is int:
                current.set_attribute(attr, response.usage[key])
        return response


def _complete(config: LLMConfig, request: ChatRequest) -> ChatResponse:
    if not config.api_key:
        raise LLMError("authentication")
    if {"model", "messages", "stream"} & request.parameters.keys():
        raise ValueError("model, messages and stream cannot be overridden in parameters")
    payload = {"model": config.model, "messages": request.messages, **request.parameters}
    url = config.endpoint.rstrip("/") + "/chat/completions"
    with httpx.Client(timeout=config.timeout) as client:
        for attempt in range(config.network_retries + 1):
            response = None
            try:
                response = client.post(url, json=payload, headers={"Authorization": "Bearer " + config.api_key})
            except (httpx.InvalidURL, httpx.UnsupportedProtocol):
                raise LLMError("request") from None
            except httpx.TimeoutException:
                error = LLMError("timeout")
            except httpx.TransportError:
                error = LLMError("network")
            except httpx.HTTPError:
                raise LLMError("protocol") from None
            else:
                status = response.status_code
                if response.is_success:
                    try:
                        return _decode_response(response)
                    except LLMError as exc:
                        _record_transport_response(config, request, response, exc, attempt)
                        raise
                category = (
                    "authentication" if status in {401, 403} else
                    "rate_limit" if status == 429 else
                    "server" if status >= 500 else "request"
                )
                error = LLMError(category, status)
                _record_transport_response(config, request, response, error, attempt)
                if status not in {408, 429, 500, 502, 503, 504}:
                    raise error
            if response is None:
                from backend.llm.diagnostics import record_failure
                record_failure(stage='transport.attempt', request=request, error=error, model=config.model,
                               secrets=(config.api_key,), context={'network_attempt': attempt + 1})
            if attempt == config.network_retries:
                raise error from None
            time.sleep(_retry_delay(response, attempt, config.max_retry_delay))
    raise AssertionError("unreachable")


def _record_transport_response(config, request, response, error, attempt):
    from backend.llm.diagnostics import record_failure

    record_failure(stage='transport.response', request=request, error=error, model=config.model,
                   secrets=(config.api_key,), raw_response=response.text,
                   context={'network_attempt': attempt + 1})


def _decode_response(response: httpx.Response) -> ChatResponse:
    """从 HTTP 响应中提取模型消息和用量，保留工具调用信息。"""
    try:
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError
        choices = data.get("choices")
        if not isinstance(choices, list):
            raise ValueError
        choice = choices[0] if choices else {}
        if not isinstance(choice, dict):
            raise ValueError
        message = choice.get("message", {})
        usage = data.get("usage", {})
        reason = choice.get("finish_reason")
        model = data.get("model")
        if not isinstance(message, dict) or not isinstance(usage, dict):
            raise ValueError
        if reason is not None and not isinstance(reason, str):
            raise ValueError
        if model is not None and not isinstance(model, str):
            raise ValueError
        return ChatResponse(message, reason, usage, model, response.headers.get("x-request-id"))
    except (ValueError, TypeError):
        raise LLMError("protocol") from None
