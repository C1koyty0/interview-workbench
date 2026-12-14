"""验证模型请求、响应解析和异常处理。"""

import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from backend.llm import transport as llm, structured_output as structured_output
from tests.llm.mock_http import mock_http


def mock_transport(monkeypatch, replies):
    requests, sleeps = [], []
    replies = iter(replies)

    def handle(request):
        requests.append(request)
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    mock_http(monkeypatch, handle)
    monkeypatch.setattr(llm.time, "sleep", sleeps.append)
    return requests, sleeps


def config(**kwargs):
    return llm.LLMConfig("https://model.example/v1", "private-test-key", "test-model", **kwargs)


def response(content="raw model output", **kwargs):
    return httpx.Response(200, json={
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "length"}],
        "usage": {"completion_tokens": 17}, "model": "resolved-model",
    }, **kwargs)


def test_transport_preserves_multimodal_history_and_metadata(monkeypatch):
    requests, sleeps = mock_transport(monkeypatch, [response(headers={"x-request-id": "request-1"})])
    messages = [{"role": "system", "content": "interview"},
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://image.example/1"}}]},
                {"role": "assistant", "content": "previous question"}, {"role": "user", "content": "answer"}]
    parameters = {"max_tokens": 50, "temperature": 0.4}
    result = llm.complete(config(), llm.ChatRequest(messages, parameters))
    assert json.loads(requests[0].content) == {"model": "test-model", "messages": messages, **parameters}
    assert requests[0].url == "https://model.example/v1/chat/completions"
    assert result.content == "raw model output"
    assert result.finish_reason == "length"
    assert result.usage == {"completion_tokens": 17}
    assert result.model == "resolved-model"
    assert result.request_id == "request-1"
    assert sleeps == []


@pytest.mark.parametrize("status,category,retried", [
    (400, "request", False), (401, "authentication", False), (403, "authentication", False),
    (429, "rate_limit", True), (500, "server", True), (502, "server", True), (501, "server", False),
])
def test_http_errors_have_bounded_retries_and_safe_diagnostics(monkeypatch, status, category, retried):
    requests, sleeps = mock_transport(monkeypatch, [httpx.Response(status, text="private-test-key private resume")] * 3)
    with pytest.raises(llm.LLMError) as error:
        llm.complete(config(network_retries=1), llm.ChatRequest([{"role": "user", "content": "private resume"}]))
    assert error.value.category == category
    assert error.value.status_code == status
    assert "private" not in str(error.value)
    assert error.value.__cause__ is None
    assert len(requests) == (2 if retried else 1)
    assert len(sleeps) == (1 if retried else 0)
    assert "private-test-key" not in repr(config())


@pytest.mark.parametrize("exception,category", [(httpx.ReadTimeout("private"), "timeout"),
                                                (httpx.ConnectError("private"), "network")])
def test_transient_transport_failure_can_retry(monkeypatch, exception, category):
    requests, sleeps = mock_transport(monkeypatch, [exception, response()])
    assert llm.complete(config(network_retries=1), llm.ChatRequest([])).content == "raw model output"
    assert len(requests) == 2
    assert sleeps == [0.5]
    mock_transport(monkeypatch, [exception])
    with pytest.raises(llm.LLMError, match=category):
        llm.complete(config(), llm.ChatRequest([]))


@pytest.mark.parametrize("retry_after,expected", [("2", 2), ("99999", 5), ("-2", 0)])
def test_retry_after_is_bounded(monkeypatch, retry_after, expected):
    _, sleeps = mock_transport(monkeypatch, [httpx.Response(429, headers={"Retry-After": retry_after}), response()])
    llm.complete(config(network_retries=1), llm.ChatRequest([]))
    assert sleeps == [expected]


def test_retry_after_accepts_http_date():
    date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=3))
    assert 1 <= llm._retry_delay(httpx.Response(429, headers={"Retry-After": date}), 0, 5) <= 3


@pytest.mark.parametrize("payload", [[], {"choices": "invalid"}, {"choices": [None]},
                                     {"choices": [{"message": "invalid"}]}, {"choices": [], "usage": []}])
def test_protocol_errors_are_not_business_repair_or_network_retry(monkeypatch, payload):
    requests, sleeps = mock_transport(monkeypatch, [httpx.Response(200, json=payload)])
    with pytest.raises(llm.LLMError, match="protocol"):
        llm.complete(config(network_retries=1), llm.ChatRequest([]))
    assert len(requests) == 1
    assert sleeps == []


def test_invalid_http_json_has_safe_protocol_error(monkeypatch):
    mock_transport(monkeypatch, [httpx.Response(200, text="private resume")])
    with pytest.raises(llm.LLMError, match="protocol"):
        llm.complete(config(), llm.ChatRequest([]))


def test_json_business_repair_can_be_disabled(monkeypatch):
    requests, _ = mock_transport(monkeypatch, [response("broken")])
    with pytest.raises(RuntimeError, match="截断") as error:
        structured_output.chat_json("JSON", "input", config=config(), repair=False)
    assert "自动重试" not in str(error.value)
    assert len(requests) == 1


def test_network_and_json_repair_have_separate_budgets(monkeypatch):
    requests, sleeps = mock_transport(monkeypatch, [
        httpx.Response(503), response("broken"), httpx.Response(429),
        httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}),
    ])
    assert structured_output.chat_json("JSON", "input", config=config(network_retries=1)) == {"ok": True}
    assert len(requests) == 4
    assert len(sleeps) == 2


def test_invalid_endpoint_is_not_retried_or_exposed(monkeypatch):
    requests, sleeps = mock_transport(monkeypatch, [httpx.UnsupportedProtocol("private endpoint")])
    with pytest.raises(llm.LLMError, match="request") as error:
        llm.complete(config(network_retries=2), llm.ChatRequest([]))
    assert "private" not in str(error.value)
    assert len(requests) == 1
    assert sleeps == []


def test_retry_after_invalid_value_uses_backoff():
    assert llm._retry_delay(httpx.Response(429, headers={"Retry-After": "nan"}), 1, 5) == 1


def test_provider_extensions_stay_in_body_and_response(monkeypatch):
    message = {"role": "assistant", "content": None, "reasoning_content": "trace", "tool_calls": []}
    usage = {"prompt_cache_hit_tokens": 8}
    reply = httpx.Response(200, json={"choices": [{"message": message}], "usage": usage})
    requests, _ = mock_transport(monkeypatch, [reply])
    params = {"thinking": {"type": "enabled"}, "timeout": 9}
    result = llm.complete(config(timeout=12), llm.ChatRequest([], params))
    assert json.loads(requests[0].content) == {"model": "test-model", "messages": [], **params}
    assert requests[0].extensions["timeout"]["read"] == 12
    assert result.message == message
    assert result.usage == usage


def test_invalid_port_is_safe_before_sdk_initialization():
    invalid = llm.LLMConfig("https://private.example:invalid", "private-key", "model")
    with pytest.raises(llm.LLMError, match="request") as error:
        llm.complete(invalid, llm.ChatRequest([]))
    assert "private" not in str(error.value)
