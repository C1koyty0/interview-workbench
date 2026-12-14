"""验证模型 JSON 输出的解析和修复。"""

import json

import httpx
import pytest

from backend.llm import transport as communication, structured_output as structured_output


def mock_completions(monkeypatch, responses):
    requests = []
    replies = iter(responses)
    original_client = httpx.Client

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(replies))

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(structured_output.settings, "openai_api_key", "test-only")
    monkeypatch.setattr(communication.httpx, "Client", lambda **kwargs: original_client(transport=transport, **kwargs))
    return requests


def completion(content, reason="stop", **message):
    return {"choices": [{"message": {"content": content, **message}, "finish_reason": reason}],
            "usage": {"completion_tokens": 1800}}


def test_truncated_json_is_regenerated_with_larger_budget(monkeypatch):
    requests = mock_completions(monkeypatch, [completion('{"score":', "length"), completion('{"score": 8}')])
    assert structured_output.chat_json("JSON", "answer", max_tokens=8000) == {"score": 8}
    assert [request["max_tokens"] for request in requests] == [8000, 16000]
    assert len(requests[1]["messages"]) == 2
    assert requests[1]["messages"][1]["content"] == "answer"


@pytest.mark.parametrize("content", ['```json\n{"score": 8}\n```', '{"score": 8}'])
def test_complete_json_and_code_fence_are_accepted(monkeypatch, content):
    requests = mock_completions(monkeypatch, [completion(content)])
    assert structured_output.chat_json("JSON", "answer") == {"score": 8}
    assert len(requests) == 1


@pytest.mark.parametrize("content", ['{"reference_answer": "unfinished', 'Here is your review', '[]', 'null', '', None])
def test_invalid_output_has_one_retry_and_preserves_diagnostics(monkeypatch, content):
    requests = mock_completions(monkeypatch, [completion(content), completion(content)])
    with pytest.raises(RuntimeError, match="自动重试后仍失败") as error:
        structured_output.chat_json("JSON", "answer")
    assert "finish_reason='stop'" in str(error.value)
    assert "completion_tokens=1800" in str(error.value)
    assert len(requests) == 2


def test_valid_looking_json_with_length_reason_is_not_accepted(monkeypatch):
    requests = mock_completions(monkeypatch, [completion('{"score": 8}', "length")] * 2)
    with pytest.raises(RuntimeError, match="模型输出被截断"):
        structured_output.chat_json("JSON", "answer")
    assert len(requests) == 2


@pytest.mark.parametrize("reason,message", [("content_filter", {}), ("stop", {"refusal": "refused"})])
def test_refusal_is_not_retried(monkeypatch, reason, message):
    requests = mock_completions(monkeypatch, [completion(None, reason, **message)])
    with pytest.raises(RuntimeError, match="拒绝生成"):
        structured_output.chat_json("JSON", "answer")
    assert len(requests) == 1


def test_invalid_json_is_regenerated_without_reusing_broken_response(monkeypatch):
    requests = mock_completions(monkeypatch, [completion('broken'), completion('{"ok": true}')])
    assert structured_output.chat_json("JSON", "answer") == {"ok": True}
    assert "完整、合法的 JSON" in requests[1]["messages"][0]["content"]


def test_empty_choices_does_not_raise_index_error(monkeypatch):
    mock_completions(monkeypatch, [{"choices": []}] * 2)
    with pytest.raises(RuntimeError, match="没有返回文本内容"):
        structured_output.chat_json("JSON", "answer")
