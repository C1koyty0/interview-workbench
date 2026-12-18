import json

import pytest

from backend.knowledge import analysis, review
from backend.knowledge.tasks import Tasks
from backend.llm.transport import ChatResponse, LLMConfig


@pytest.mark.parametrize('stage,budget', [(analysis, 8192), (review, 16384)])
def test_fixed_budget_request_and_cache_isolation(tmp_path, monkeypatch, stage, budget):
    source = dict(id='s', name='n', domain='d', content='evidence')
    candidate = dict(source=source, claims=[dict(id='c', conclusion='claim', quote='evidence')], version=1)
    row = source if stage is analysis else candidate
    config = LLMConfig('https://example.test', 'secret', 'model')
    path = tmp_path / 'tasks.db'
    new_key = stage.work_key(row, config)
    with monkeypatch.context() as legacy:
        legacy.setitem(stage.PARAMETERS, 'max_tokens', 4096)
        old_key = stage.work_key(row, config)
    assert old_key != new_key
    tasks = Tasks(path)
    _, token = tasks.claim(old_key, 10)
    assert tasks.finish(old_key, token, result={'legacy': True})
    calls = []

    def complete(config, request):
        calls.append(request)
        assert request.parameters == {'response_format': {'type': 'json_object'}, 'max_tokens': budget, 'temperature': 0.2}
        payload = ({'claims': [{'conclusion': 'claim', 'quote': 'evidence'}]} if stage is analysis else
                   {'decisions': [{'id': 'c', 'decision': 'accept', 'reason': 'valid', 'issues': []}]})
        return ChatResponse({'content': json.dumps(payload)}, 'stop', {}, 'model', None)

    run = stage.analyze if stage is analysis else stage.review
    assert run(path, config, [row], complete=complete)['committed'] == 1
    assert run(path, config, [row], complete=complete)['cached'] == 1
    assert len(calls) == 1
    assert tasks.history(old_key) == {'legacy': True}
    assert tasks.history(new_key) != {'legacy': True}
