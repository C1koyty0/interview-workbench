"""发送兼容 OpenAI 的对话请求。调用 complete(config, request) 获取 ChatResponse。"""

import math
from dataclasses import dataclass, field
from typing import Any

import httpx
from httpx import Client as HTTPClient
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

from backend.digests import text_digest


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
    capture_content: bool = True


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


def complete(config: LLMConfig, request: ChatRequest) -> ChatResponse:
    """按传入配置发送请求并处理重试，业务层负责校验回答内容。"""
    from backend.llm.diagnostics import record_failure
    from backend.tracing import span, safe_json

    with span('llm.chat', 'LLM', {'llm.model_name': config.model}) as current:
        current.set_attribute('input.mime_type', 'application/json')
        if request.capture_content:
            current.set_attribute('input.value', safe_json(request.messages, config.api_key))
        current.set_attribute('llm.invocation_parameters', safe_json(request.parameters, config.api_key))
        prompt = safe_json([m for m in request.messages if m.get('role') == 'system'], config.api_key)
        current.set_attribute('llm.prompt_content.hash', text_digest(prompt))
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
        if request.capture_content:
            current.set_attribute('output.value', safe_json(response.message, config.api_key))
        if response.finish_reason:
            current.set_attribute('llm.finish_reason', response.finish_reason if request.capture_content or response.finish_reason in {'stop', 'length', 'content_filter', 'tool_calls'} else 'unknown')
        for key, attr in [('prompt_tokens', 'llm.token_count.prompt'), ('completion_tokens', 'llm.token_count.completion'),
                          ('total_tokens', 'llm.token_count.total'),
                          ('prompt_cache_hit_tokens', 'llm.token_count.prompt_cache_hit'),
                          ('prompt_cache_miss_tokens', 'llm.token_count.prompt_cache_miss')]:
            if type(response.usage.get(key)) is int:
                current.set_attribute(attr, response.usage[key])
        details = response.usage.get('completion_tokens_details')
        reasoning = details.get('reasoning_tokens') if isinstance(details, dict) else None
        if type(reasoning) is int and reasoning >= 0:
            current.set_attribute('llm.token_count.reasoning', reasoning)
        return response


class _ChatClient(OpenAI):
    def __init__(self, config: LLMConfig, endpoint: httpx.URL):
        self._delay_limit = config.max_retry_delay
        super().__init__(api_key=config.api_key, base_url=endpoint, timeout=config.timeout,
                         max_retries=config.network_retries, http_client=HTTPClient(timeout=config.timeout))

    @property
    def default_headers(self) -> dict[str, str]:
        # 兼容服务可以指向第三方。只发送本次配置的认证信息，隔离 SDK 的全局环境请求头。
        return {"Accept": "application/json", "Content-Type": "application/json", **self.auth_headers}

    def _calculate_retry_timeout(self, remaining_retries, options, response_headers=None) -> float:
        # SDK 没有公开的单次退避上限配置。仅限制最终延迟，重试判断和退避算法交给 SDK。
        delay = super()._calculate_retry_timeout(remaining_retries, options, response_headers)
        return min(delay, self._delay_limit)


def _complete(config: LLMConfig, request: ChatRequest) -> ChatResponse:
    if not config.api_key:
        raise LLMError("authentication")
    if {"model", "messages", "stream"} & request.parameters.keys():
        raise ValueError("model, messages and stream cannot be overridden in parameters")
    try:
        endpoint = httpx.URL(config.endpoint)
    except httpx.InvalidURL:
        raise LLMError("request") from None
    if endpoint.scheme not in {"http", "https"} or not endpoint.host:
        raise LLMError("request")

    with _ChatClient(config, endpoint) as client:
        # 仅显式支持的生成参数交给 SDK；供应商扩展不能覆盖客户端的 timeout 等控制项。
        extensions = request.parameters.copy()
        standard = {key: extensions.pop(key) for key in (
            "tools", "tool_choice", "temperature", "max_tokens", "response_format",
        ) if key in extensions}
        try:
            raw = client.chat.completions.with_raw_response.create(
                model=config.model, messages=request.messages, extra_body=extensions, **standard,
            )
        except APITimeoutError:
            raise LLMError("timeout") from None
        except APIConnectionError:
            raise LLMError("network") from None
        except APIStatusError as exc:
            status = exc.status_code
            category = ("authentication" if status in {401, 403} else
                        "rate_limit" if status == 429 else "server" if status >= 500 else "request")
            error = LLMError(category, status)
            _record_transport_response(config, request, exc.response, error)
            raise error from None
        try:
            return _decode_response(raw.http_response)
        except LLMError as exc:
            _record_transport_response(config, request, raw.http_response, exc)
            raise


def _record_transport_response(config, request, response, error):
    from backend.llm.diagnostics import record_failure

    record_failure(stage='transport.response', request=request, error=error, model=config.model,
                   secrets=(config.api_key,), raw_response=response.text,
                   context={'network_attempt': 1 + int(response.request.headers.get('x-stainless-retry-count', 0))})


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


class GenerationError(Exception):
    """A completed model call that did not yield usable text."""

    def __init__(self, category: str, finish_reason: str):
        self.category = category
        self.finish_reason = finish_reason
        super().__init__(category)


def generation_request(config: LLMConfig, system: str, user: str, parameters: dict, *,
                       thinking: bool | None = None, capture_content: bool = True) -> ChatRequest:
    """Assemble one system/user completion. Business validation stays with the caller."""
    prepared = generation_parameters(config, parameters, thinking=thinking)
    return ChatRequest([{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
                       prepared, capture_content=capture_content)


def require_content(response: ChatResponse) -> str:
    """Return text from a normal stop, or raise a stable generation error."""
    reason = response.finish_reason
    normalized = reason if reason in {'stop', 'length', 'content_filter'} else 'other'
    if reason == 'content_filter':
        raise GenerationError('content_filter', normalized)
    if response.message.get('refusal'):
        raise GenerationError('refusal', normalized)
    if reason == 'length':
        raise GenerationError('truncated', normalized)
    content = response.content
    if not isinstance(content, str) or not content.strip():
        raise GenerationError('empty_response', normalized)
    if reason != 'stop':
        raise GenerationError('unexpected_finish', normalized)
    return content


def generation_parameters(config: LLMConfig, parameters: dict, *, thinking: bool | None = None) -> dict:
    """Map explicit reasoning policy only for verified provider capabilities."""
    if thinking is not None and not supports_thinking(config):
        raise ValueError('Explicit thinking is unsupported for this provider')
    result = parameters.copy()
    if thinking is not None:
        result['thinking'] = {'type': 'enabled' if thinking else 'disabled'}
    if thinking is True:
        result.pop('temperature', None)
    return result


def supports_thinking(config: LLMConfig) -> bool:
    """Identify the verified DeepSeek thinking capability."""
    from urllib.parse import urlsplit
    try:
        endpoint = urlsplit(config.endpoint)
        return (endpoint.scheme == 'https' and endpoint.hostname == 'api.deepseek.com'
                and endpoint.path.rstrip('/') in {'', '/v1'}
                and config.model in {'deepseek-flash', 'deepseek-v4-pro'})
    except ValueError:
        return False
