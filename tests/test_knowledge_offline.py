import json
from backend.knowledge.offline import run
from backend.llm.transport import ChatResponse, LLMConfig


def test_pipeline_retries_failed_review_only(tmp_path):
    """Exercise the offline contract through the real stage implementation."""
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
    second = run(path, config, rows, stage='all', complete=complete)
    assert second['extract']['calls'] == 0
    assert second['review']['calls'] == 1
    assert second['review']['committed'] == 1
    third = run(path, config, rows, stage='all', complete=complete)
    assert third['review']['calls'] == 0



def test_cli_missing_candidates(tmp_path, monkeypatch, capsys):
    """Exercise the offline contract through the real stage implementation."""
    import sys
    import pytest
    from backend.knowledge import offline
    monkeypatch.setattr(offline.settings, "knowledge_db", offline.settings.knowledge_db)
    monkeypatch.setattr(sys, 'argv', ['offline', '--database', str(tmp_path / 'db'), '--all', '--stage', 'review'])
    monkeypatch.setattr(offline, 'raw_library', lambda: [dict(id='one', name='one', domain='test', content='source')])
    monkeypatch.setattr(offline, 'load_credential', lambda: None)
    monkeypatch.setattr(offline, 'configured_llm', lambda: LLMConfig(endpoint='https://invalid.example', api_key='x', model='fake'))
    with pytest.raises(SystemExit) as exc:
        offline.main()
    assert exc.value.code == 1
    output = capsys.readouterr().out
    assert '缺少候选材料：1' in output
    assert '发布材料：0' in output


def test_cli_partial_failure_and_zero_publication(tmp_path, monkeypatch, capsys):
    """Exercise the offline contract through the real stage implementation."""
    import sys
    import pytest
    from backend.knowledge import offline
    monkeypatch.setattr(offline.settings, "knowledge_db", offline.settings.knowledge_db)
    from backend.llm import transport
    rows = [dict(id=str(i), name=str(i), domain='test', content='source') for i in range(2)]
    monkeypatch.setattr(sys, 'argv', ['offline', '--database', str(tmp_path / 'db'), '--all', '--stage', 'all'])
    monkeypatch.setattr(offline, 'raw_library', lambda: rows)
    monkeypatch.setattr(offline, 'load_credential', lambda: None)
    monkeypatch.setattr(offline, 'configured_llm', lambda: LLMConfig(endpoint='https://invalid.example', api_key='x', model='fake'))

    def complete(config, request):
        payload = json.loads(request.messages[-1]['content'])
        if 'claims' not in payload:
            result = {'claims': [dict(conclusion='claim', quote='source')]}
        elif payload['source']['name'] == '1':
            result = {'decisions': []}
        else:
            result = {'decisions': [dict(id=c['id'], decision='accept', reason='verified', issues=[]) for c in payload['claims']]}
        return ChatResponse({'content': json.dumps(result)}, 'stop', {}, 'fake', None)

    monkeypatch.setattr(transport, 'complete', complete)
    with pytest.raises(SystemExit) as exc:
        offline.main()
    assert exc.value.code == 1
    assert '发布材料：1' in capsys.readouterr().out
    # Review must still report existing publications when a peer task fails.
    sys.argv[-1] = 'review'
    with pytest.raises(SystemExit):
        offline.main()
    assert '发布材料：1' in capsys.readouterr().out


def test_cli_extract_keeps_flat_counts(tmp_path, monkeypatch, capsys):
    """Default and explicit extraction retain the original flat stdout contract."""
    import ast
    import sys
    from backend.knowledge import offline
    monkeypatch.setattr(offline.settings, "knowledge_db", offline.settings.knowledge_db)
    monkeypatch.setattr(offline, 'raw_library', lambda: [])
    monkeypatch.setattr(offline, 'load_credential', lambda: None)
    monkeypatch.setattr(offline, 'configured_llm', lambda: LLMConfig(endpoint='https://invalid.example', api_key='x', model='fake'))
    for suffix in ([], ['--stage', 'extract']):
        monkeypatch.setattr(sys, 'argv', ['offline', '--database', str(tmp_path / 'db'), '--all', *suffix])
        offline.main()
        output = ast.literal_eval(capsys.readouterr().out.strip())
        assert set(output) == {'calls', 'cached', 'skipped', 'committed', 'failed', 'discarded'}
        assert all(value == 0 for value in output.values())
