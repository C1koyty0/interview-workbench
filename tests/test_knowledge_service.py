import json
from backend.knowledge.service import run
from backend.llm.transport import ChatResponse, LLMConfig


def test_pipeline_retries_failed_review_only(tmp_path):
    """Exercise the explicitly contract through the real stage implementation."""
    config = LLMConfig(endpoint='https://invalid.example', api_key='test', model='extract')
    rows = [dict(id=str(i), name=str(i), domain='test', content='quoted source') for i in range(2)]
    calls = []
    fail = True

    def complete(config, request):
        nonlocal fail
        payload = json.loads(request.messages[-1]['content'])
        calls.append(payload)
        if 'claims' not in payload:
            result = {'claims': [{'conclusion': 'conclusion', 'quote': 'quoted source'}]}
        elif payload['source']['name'] == '1' and fail:
            fail = False
            result = {'decisions': []}
        else:
            result = {'decisions': [dict(id=c['id'], decision='accept', reason='verified', issues=[])
                                    for c in payload['claims']]}
        return ChatResponse({'content': json.dumps(result)}, 'stop', {}, 'fake', None)

    path = tmp_path / 'knowledge.db'
    first = run(path, config, rows, stage='all', complete=complete)
    assert first['extract']['calls'] == 2
    assert first['review']['failed'] == 1
    assert first['review']['committed'] == 1
    assert first['review']['published'] == 1
    second = run(path, config, rows, stage='all', complete=complete)
    assert second['extract']['calls'] == 0
    assert second['review']['calls'] == 1
    assert second['review']['committed'] == 1
    third = run(path, config, rows, stage='all', complete=complete)
    assert third['review']['calls'] == 0


def test_review_missing_candidates(tmp_path):
    config = LLMConfig(endpoint='https://invalid.example', api_key='test', model='fake')
    result = run(tmp_path / 'db', config, [dict(id='one', name='one', domain='test', content='source')], stage='review')
    assert result['review']['missing_candidates'] == 1
    assert result['review']['published'] == 0
