"""验证追踪数据和业务执行之间的隔离。"""

import json

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from backend.llm import transport as llm
from backend import tracing
from backend.llm.transport import ChatRequest, ChatResponse, LLMConfig


@pytest.fixture
def spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, '_provider', provider)
    yield exporter
    provider.shutdown()


def test_llm_spans_have_inputs_outputs_usage_and_parent(spans, monkeypatch):
    monkeypatch.setattr(llm, '_complete', lambda *_: ChatResponse({'content': '{"ok":true}'}, 'stop',
                        {'prompt_tokens': 7, 'completion_tokens': 3, 'total_tokens': 10,
                         'prompt_cache_hit_tokens': 5, 'prompt_cache_miss_tokens': 2}, 'model', None))
    with tracing.span('turn', attributes={'session.id': 'interview-1'}) as parent:
        llm.complete(LLMConfig('https://private.example', 'secret-value', 'model'),
                     ChatRequest([{'role': 'user', 'content': 'answer secret-value'}]))
    results = spans.get_finished_spans()
    generation = next(s for s in results if s.name == 'llm.chat')
    assert generation.parent.span_id == parent.get_span_context().span_id
    assert generation.attributes['openinference.span.kind'] == 'LLM'
    assert generation.attributes['llm.token_count.total'] == 10
    assert generation.attributes['llm.token_count.prompt_cache_hit'] == 5
    assert generation.attributes['llm.token_count.prompt_cache_miss'] == 2
    assert 'secret-value' not in json.dumps(dict(generation.attributes))
    assert 'private.example' not in json.dumps(dict(generation.attributes))


def test_business_failure_is_error_without_exception_body(spans):
    with tracing.span('parse'):
        tracing.mark_failure('invalid_output', 'artifact-1')
    result = spans.get_finished_spans()[0]
    assert result.status.status_code == StatusCode.ERROR
    assert result.events[0].attributes['artifact_id'] == 'artifact-1'
    with pytest.raises(ValueError):
        with tracing.span('failure'):
            raise ValueError('private content')
    failed = spans.get_finished_spans()[-1]
    assert failed.status.description == 'ValueError'
    assert not failed.events


def test_disabled_tracing_does_not_change_call(monkeypatch):
    monkeypatch.setattr(tracing, '_provider', None)
    with tracing.span('disabled') as current:
        assert not current.is_recording()


def test_decorator_associates_session_and_propagates_to_thread(spans):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    @tracing.traced('child')
    def child(session_id):
        return trace.get_current_span().get_span_context().trace_id
    with tracing.span('review') as parent:
        with ThreadPoolExecutor(max_workers=1) as pool:
            child_trace = pool.submit(copy_context().run, child, 'session-1').result()
    assert child_trace == parent.get_span_context().trace_id
    result = next(s for s in spans.get_finished_spans() if s.name == 'child')
    assert result.attributes['session.id'] == 'session-1'


def test_local_export_bypasses_environment_proxy(monkeypatch):
    captured = {}
    class Exporter:
        def __init__(self, **kwargs): captured.update(kwargs)
    class Processor:
        def __init__(self, *args, **kwargs): pass
        def shutdown(self): pass
    monkeypatch.setattr(tracing, '_provider', None)
    monkeypatch.setattr(tracing.settings, 'phoenix_enabled', True)
    monkeypatch.setattr(tracing.settings, 'phoenix_endpoint', 'http://localhost:6006/v1/traces')
    monkeypatch.setattr(tracing, 'OTLPSpanExporter', Exporter)
    monkeypatch.setattr(tracing, 'BatchSpanProcessor', Processor)
    tracing.setup_tracing()
    assert captured['session'].trust_env is False
    tracing.shutdown_tracing()


def test_supplier_version_is_distinct_from_dynamic_system_hash(spans, monkeypatch):
    from backend.prompts.loader import published
    monkeypatch.setattr(llm, '_complete', lambda *_: ChatResponse({'content': '{}'}, 'stop', {}, 'model', None))
    prompt = published('resume-deep-dive').model_copy(update={'source': 'remote', 'version': 'phoenix-version-1'})
    for text in ['candidate A', 'candidate B']:
        llm.complete(LLMConfig('https://private.example', 'secret', 'model'),
                     ChatRequest(prompt.render({'body': text}), {}, (prompt.reference(),)))
    calls = spans.get_finished_spans()
    assert all(s.attributes['llm.prompt_template.version'] == 'phoenix-version-1' for s in calls)
    assert all(s.attributes['prompt.supplier'] == 'phoenix' for s in calls)
    assert all(s.attributes['prompt.content_hash'] == prompt.content_hash for s in calls)


def test_json_repair_references_are_fixed_before_model_call(spans, monkeypatch):
    from backend.llm import structured_output as structured_output
    from backend.prompts.loader import freeze_bundle, prompt_arguments
    bundle = freeze_bundle('model-connection-check')
    calls = []
    def model(config, request):
        calls.append(request)
        return ChatResponse({'content': 'broken' if len(calls) == 1 else '{"ok":true}'}, 'stop', {}, 'm', None)
    monkeypatch.setattr(structured_output, 'complete', model)
    monkeypatch.setattr(structured_output, 'load_prompt', lambda *_: pytest.fail('must not reload'))
    assert structured_output.chat_json(*prompt_arguments(bundle), config=LLMConfig('https://test', 'key', 'm'),
                                       prompt_bundle=bundle)['ok']
    assert [len(c.prompt_refs) for c in calls] == [1, 2]
    assert calls[0].prompt_refs[0] == calls[1].prompt_refs[0]
    assert calls[1].prompt_refs[1]['name'] == 'structured-json-repair'
    assert calls[0].messages[1] == calls[1].messages[1]


def test_prompt_reference_diagnostics_redact_nested_tuple_credentials(tmp_path, monkeypatch):
    from backend.llm import diagnostics as llm_diagnostics
    monkeypatch.setattr(llm_diagnostics.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(llm_diagnostics.settings, 'phoenix_registry_key', 'registry-private')
    request = ChatRequest([{'role': 'user', 'content': 'test'}], {},
                          ({'name': 'registry-private', 'version': 'model-private'},))
    artifact = llm_diagnostics.record_failure(stage='test', request=request, secrets=('model-private',))
    content = (tmp_path / 'llm-failures' / (artifact + '.json')).read_text()
    assert 'registry-private' not in content and 'model-private' not in content


def test_metadata_only_transport_trace(spans, monkeypatch):
    import httpx
    from tests.llm.mock_http import mock_http

    mock_http(monkeypatch, lambda _: httpx.Response(200, json={
        'choices': [{'message': {'content': 'PRIVATE_OUTPUT', 'refusal': 'PRIVATE_REFUSAL',
                                 'reasoning_content': 'PRIVATE_REASONING'}, 'finish_reason': 'PRIVATE_FINISH'}],
        'usage': {'completion_tokens': 12, 'completion_tokens_details': {'reasoning_tokens': 8}},
        'model': 'PRIVATE_MODEL',
    }))
    llm.complete(LLMConfig('https://example.test/v1', 'PRIVATE_KEY', 'model'),
                 ChatRequest([{'role': 'system', 'content': 'PRIVATE_SYSTEM'},
                              {'role': 'user', 'content': 'PRIVATE_INPUT'}], {'max_tokens': 4096},
                             capture_content=False))
    result = spans.get_finished_spans()[-1]
    attrs = dict(result.attributes)
    assert 'PRIVATE' not in json.dumps(attrs)
    assert 'llm.prompt_content.hash' not in attrs
    assert 'input.value' not in attrs and 'output.value' not in attrs
    assert attrs['llm.finish_reason'] == 'other'
    assert attrs['llm.token_count.reasoning'] == 8
    assert attrs['llm.token_count.completion'] == 12
