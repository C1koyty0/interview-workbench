"""验证本地失败诊断的写入和敏感信息处理。"""

import json
import stat

import httpx

from backend.llm import transport as llm, diagnostics as diagnostics
from backend.llm.transport import ChatRequest, ChatResponse, LLMConfig
from tests.llm.mock_http import mock_http


def test_failure_artifact_preserves_request_response_and_redacts_secrets(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(diagnostics.settings, 'data_dir', tmp_path)
    secret = 'key-with-"quote'
    request = ChatRequest([{'role': 'user', 'content': 'private answer ' + secret}], {'max_tokens': 2400})
    response = ChatResponse({'content': 'not json ' + secret}, 'stop', {'completion_tokens': 19}, 'model', 'upstream')
    try:
        json.loads(response.content)
    except json.JSONDecodeError as exc:
        artifact = diagnostics.record_failure(stage='test', request=request, response=response, error=exc,
                                              secrets=(secret,), context={'attempt': 2})
    path = tmp_path / 'llm-failures' / f'{artifact}.json'
    data = json.loads(path.read_text())
    assert data['request']['messages'][0]['content'] == 'private answer [REDACTED]'
    assert data['response']['message']['content'] == 'not json [REDACTED]'
    assert data['parse_error']['position'] == 0
    assert data['context']['attempt'] == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert 'private answer' not in caplog.text


def test_failure_artifacts_are_unique_and_io_failure_is_nonfatal(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.settings, 'data_dir', tmp_path)
    first = diagnostics.record_failure(stage='test')
    second = diagnostics.record_failure(stage='test')
    assert first != second
    (tmp_path / 'file').write_text('blocked')
    monkeypatch.setattr(diagnostics.settings, 'data_dir', tmp_path / 'file')
    assert diagnostics.record_failure(stage='test') is None


def test_http_failure_records_payload_and_raw_response_without_auth_header(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.settings, 'data_dir', tmp_path)
    mock_http(monkeypatch, lambda _: httpx.Response(400, text='upstream error with test-secret'))
    try:
        llm.complete(LLMConfig('https://example.com/v1', 'test-secret', 'model'),
                     ChatRequest([{'role': 'user', 'content': 'candidate answer'}]))
    except llm.LLMError:
        pass
    data = [json.loads(path.read_text()) for path in (tmp_path / 'llm-failures').glob('*.json')]
    raw = next(item for item in data if item['stage'] == 'transport.response')
    assert raw['raw_response'] == 'upstream error with [REDACTED]'
    assert raw['request']['messages'][0]['content'] == 'candidate answer'
    assert raw['http_status'] == 400
    assert all('Authorization' not in json.dumps(item) for item in data)


def test_metadata_only_http_and_protocol_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.settings, 'data_dir', tmp_path)
    for status in (400, 200):
        mock_http(monkeypatch, lambda _: httpx.Response(status, text='PRIVATE_RESPONSE'))
        try:
            llm.complete(LLMConfig('https://example.com/v1', 'PRIVATE_KEY', 'model'),
                         ChatRequest([{'role': 'user', 'content': 'PRIVATE_INPUT'}], capture_content=False))
        except llm.LLMError:
            pass
    files = list((tmp_path / 'llm-failures').glob('*.json'))
    assert len(files) == 4
    for path in files:
        text = path.read_text()
        assert 'PRIVATE' not in text
        payload = json.loads(text)
        assert payload['request'] is payload['response'] is payload['raw_response'] is None
