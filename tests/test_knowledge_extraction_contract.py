"""Synthetic extraction contract and privacy checks."""
import json
import sqlite3
import pytest
from backend.knowledge import analysis
from backend.llm.transport import LLMConfig, ChatResponse

ROW = {'id': 'synthetic', 'name': 'Sample', 'domain': 'systems', 'content': 'Evidence'}
CONFIG = LLMConfig('https://api.deepseek.com', 'fake', 'deepseek-flash')


def test_generation_contract():
    requests = [analysis.request(ROW, CONFIG, max_tokens=budget, thinking=thinking)
                for budget, thinking in [(4096, False), (8192, False), (8192, True)]]
    assert [r.parameters['max_tokens'] for r in requests] == [4096, 8192, 8192]
    assert [r.parameters['thinking']['type'] for r in requests] == ['disabled', 'disabled', 'enabled']
    assert all(not r.capture_content for r in requests)
    assert 'temperature' not in requests[-1].parameters
    assert analysis.work_key(ROW, CONFIG) == analysis.work_key(ROW, LLMConfig(CONFIG.endpoint, 'fake', CONFIG.model, timeout=1))
    unknown = LLMConfig('https://example.test/v1', 'fake', 'm')
    assert 'thinking' not in analysis.request(ROW, unknown).parameters
    with pytest.raises(ValueError):
        analysis.request(ROW, unknown, thinking=False)


@pytest.mark.parametrize('reason,message,error', [
    ('length', {'content': 'private'}, 'truncated'),
    ('content_filter', {'content': 'private'}, 'content_filter'),
    ('stop', {'refusal': 'private'}, 'refusal'),
    ('stop', {'content': ''}, 'empty_response'),
    ('private', {'content': 'private'}, 'unexpected_finish'),
    ('stop', {'content': json.dumps({'claims': [{'conclusion': 'A', 'quote': 'Evidence'}, {'conclusion': ' a ', 'quote': 'Evidence'}]})}, 'duplicate_claims'),
])
def test_failure_diagnostics(tmp_path, reason, message, error):
    path = tmp_path / 'synthetic.db'
    calls = []
    def complete(*args):
        calls.append(args)
        return ChatResponse(message, reason, {'total_tokens': 5, 'private': 'private'}, 'private', None)
    assert analysis.analyze(path, CONFIG, [ROW], complete=complete)['failed'] == 1
    assert len(calls) == 1
    with sqlite3.connect(path) as db:
        row = db.execute('SELECT error,usage,model,diagnostics FROM knowledge_attempts').fetchone()
    assert row[0] == error
    assert row[1] is None
    assert 'private' not in str(row)
    assert json.loads(row[3])['max_tokens'] == 4096


def test_long_contiguous_quote_rejected(tmp_path):
    row = {**ROW, 'content': 'x' * 241}
    response = ChatResponse({'content': json.dumps({'claims': [{'conclusion': 'A', 'quote': row['content']}]})}, 'stop', {}, 'm', None)
    path = tmp_path / 'long.db'
    assert analysis.analyze(path, CONFIG, [row], complete=lambda *_: response)['failed'] == 1
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT error FROM knowledge_attempts').fetchone()[0] == 'schema'


def test_migration_preserves_success(tmp_path):
    from backend.knowledge.tasks import Tasks
    path = tmp_path / 'legacy.db'
    tasks = Tasks(path)
    key = ('legacy', 'input', 'extract', 'old-contract')
    _, token = tasks.claim(key, 60)
    assert tasks.finish(key, token, result={'old': True})
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE knowledge_attempts DROP COLUMN diagnostics')
    migrated = Tasks(path)
    assert migrated.history(key) == {'old': True}
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT diagnostics FROM knowledge_attempts').fetchone()[0] is None


def test_private_failure_artifact(tmp_path, monkeypatch):
    from backend.llm import diagnostics
    monkeypatch.setattr(diagnostics.settings, 'data_dir', tmp_path)
    req = analysis.request(ROW, CONFIG)
    artifact = diagnostics.record_failure(stage='transport', request=req, raw_response='private output')
    text = (tmp_path / 'llm-failures' / (artifact + '.json')).read_text()
    assert 'private output' not in text
    assert 'Evidence' not in text
    assert 'messages' not in text


def test_private_trace(monkeypatch):
    from contextlib import contextmanager
    from backend import tracing
    from backend.llm import transport
    attributes = {}
    class Span:
        def set_attribute(self, key, value):
            attributes[key] = value
    @contextmanager
    def span(*args):
        yield Span()
    monkeypatch.setattr(tracing, 'span', span)
    monkeypatch.setattr(transport, '_complete', lambda *_: ChatResponse({'content': 'private output'}, 'private reason', {}, 'm', None))
    transport.complete(CONFIG, analysis.request(ROW, CONFIG))
    assert 'input.value' not in attributes
    assert 'output.value' not in attributes
    assert attributes['llm.finish_reason'] == 'unknown'
    assert 'Evidence' not in str(attributes)
