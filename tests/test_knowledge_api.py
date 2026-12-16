"""Exercise the HTTP workflow with synthetic PDF and instrumented mock transport."""
import json
import time
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from backend import tracing
from backend.api import app
from backend.config import settings
from backend.knowledge import router as knowledge_router
from backend.llm import transport
from tests.test_knowledge import _pdf_stream


def test_processing_http_workflow(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'knowledge_db', tmp_path / 'knowledge.db')
    config = transport.LLMConfig(endpoint='https://invalid.example', api_key='synthetic', model='fake')
    monkeypatch.setattr(knowledge_router, 'configs', lambda review_model=None: (config, config))
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, '_provider', provider)
    def complete(config, request):
        payload = json.loads(request.messages[-1]['content'])
        result = ({'claims': [{'conclusion': 'Example claim', 'quote': 'Example'}]}
                  if 'claims' not in payload else
                  {'decisions': [dict(id=c['id'], decision='accept', reason='verified', issues=[]) for c in payload['claims']]})
        return transport.ChatResponse({'content': json.dumps(result)}, 'stop', {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5}, 'fake', None)
    monkeypatch.setattr(transport, '_complete', complete)
    client = TestClient(app)
    response = client.post('/api/knowledge/imports', files={'files': ('synthetic.pdf', _pdf_stream(), 'application/pdf')})
    assert response.status_code == 200, response.text
    materials = client.get('/api/knowledge/materials').json()
    assert len(materials) == 1
    response = client.post('/api/knowledge/jobs', json={'all': True, 'stage': 'all'})
    assert response.status_code == 202, response.text
    job_id = response.json()['id']
    deadline = time.monotonic() + 5
    while True:
        job = client.get('/api/knowledge/jobs/' + job_id).json()
        if job['state'] != 'running' or time.monotonic() > deadline:
            break
        time.sleep(.01)
    assert job['state'] == 'succeeded', job
    detail = client.get('/api/knowledge/materials/' + materials[0]['id']).json()
    claim = detail['candidate']['claims'][0]
    assert client.get('/api/knowledge/published').json()
    response = client.post('/api/knowledge/decisions', json=dict(claim_id=claim['id'], decision='reject', reason='synthetic correction', actor='test'))
    assert response.status_code == 200, response.text
    assert len(client.get('/api/knowledge/decisions').json()) == 1
    assert client.get('/api/knowledge/published').json() == []
    spans = exporter.get_finished_spans()
    stages = {s.context.span_id: s.name for s in spans if s.name in {'knowledge.extract', 'knowledge.review'}}
    calls = [s for s in spans if s.name == 'llm.chat']
    assert len(calls) == 2
    assert {stages[s.parent.span_id] for s in calls} == {'knowledge.extract', 'knowledge.review'}
    assert all(s.attributes['llm.token_count.total'] == 5 for s in calls)
    provider.shutdown()
