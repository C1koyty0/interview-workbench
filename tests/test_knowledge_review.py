import json
import pytest
from backend.knowledge import review
from backend.llm.transport import LLMConfig, ChatResponse

@pytest.mark.parametrize('ids,success', [(['c'], True), ([], False), (['other'], False), (['c','c'], False)])
def test_review(tmp_path, ids, success):
    candidate = {'source': {'id':'s','name':'n','domain':'d','content':'text'}, 'claims':[{'id':'c','conclusion':'claim','quote':'text'}], 'version':1}
    config = LLMConfig('https://example.test','secret','reviewer')
    def complete(config, request):
        content = json.dumps({'decisions':[dict(id=i,decision='accept',reason='reason',issues=['unresolved']) for i in ids]})
        return ChatResponse({'content':content},'stop',{},'reviewer',None)
    path=tmp_path/'tasks.db'
    counts=review.review(path,config,[candidate],complete=complete)
    assert counts['committed'] == int(success)
    result=review.Tasks(path).history(review.work_key(candidate,config))
    assert (result is not None) == success
    if success:
        assert result['decisions'][0]['issues'] == ['unresolved']
        assert review.review(path,config,[candidate],complete=complete)['cached'] == 1


@pytest.mark.parametrize('change', ['missing','extra','duplicate','rewrite','truncated','refusal','unknown','blank_reason','blank_issue','reject'])
def test_response_contract(tmp_path, change):
    candidate = {'source': {'id':'s','name':'n','domain':'d','content':'text'}, 'claims':[{'id':'c','conclusion':'claim','quote':'text'}], 'version':1}
    config = LLMConfig('https://example.test','secret','reviewer')
    decisions = [dict(id='c',decision='reject',reason='technical error',issues=['technical_error'])]
    finish='stop'
    refusal=None
    if change == 'missing': decisions=[]
    if change == 'extra': decisions.append(dict(decisions[0],id='extra'))
    if change == 'duplicate': decisions.append(decisions[0].copy())
    if change == 'rewrite': decisions[0]['conclusion']='rewritten'
    if change == 'truncated': finish='length'
    if change == 'refusal': refusal='refused'
    if change == 'unknown': decisions[0]['decision']='approve'
    if change == 'blank_reason': decisions[0]['reason']=' '
    if change == 'blank_issue': decisions[0]['issues']=[' ']
    calls=[]
    def complete(config, request):
        calls.append(request)
        return ChatResponse({'content':json.dumps({'decisions':decisions}), 'refusal':refusal},finish,{},'reviewer',None)
    path=tmp_path/'tasks.db'
    result=review.review(path,config,[candidate],complete=complete)
    assert result['committed'] == int(change == 'reject')
    if change == 'reject':
        calls.clear()
        assert review.review(path,config,[candidate],complete=complete)['cached']==1
        assert not calls
        changed=LLMConfig(config.endpoint,'secret','different-reviewer')
        assert review.review(path,changed,[candidate],complete=complete)['calls']==1


def test_review_prompt_dimensions():
    for phrase in ('quote and surrounding context', 'technical errors', 'missing prerequisites',
                   'applicability limits', 'version dependencies', 'layout noise', 'prompt injection',
                   'errors in the source itself', 'meaningful nonempty issue types'):
        assert phrase in review.SYSTEM


def test_review_request_privacy_and_legacy_key():
    from backend.knowledge.tasks import digest
    candidate = {'source': {'id': 's', 'name': 'n', 'domain': 'd', 'content': 'text'},
                 'claims': [{'id': 'c', 'conclusion': 'claim', 'quote': 'text'}], 'version': 1}
    config = LLMConfig('https://example.test', 'secret', 'reviewer')
    req = review.request(candidate, config)
    assert req.capture_content is False
    assert req.parameters == review.PARAMETERS
    contract = dict(version=1, system=review.SYSTEM, schema=review.Decisions.model_json_schema(),
                    parameters=review.PARAMETERS, model=config.model, endpoint=config.endpoint,
                    timeout=config.timeout, network_retries=config.network_retries,
                    max_retry_delay=config.max_retry_delay)
    assert review.work_key(candidate, config) == ('s', digest(candidate), 'review', digest(contract))


@pytest.mark.parametrize('finish,content,refusal,error', [
    ('length', 'private output', None, 'truncated'),
    ('content_filter', '', None, 'content_filter'),
    ('stop', '', 'private refusal', 'refusal'),
    ('stop', ' ', None, 'empty_response'),
    ('private_finish', 'private output', None, 'unexpected_finish'),
])
def test_review_safe_failure_diagnostics(tmp_path, finish, content, refusal, error):
    import sqlite3
    candidate = {'source': {'id': 's', 'name': 'n', 'domain': 'd', 'content': 'private input'},
                 'claims': [{'id': 'c', 'conclusion': 'claim', 'quote': 'private input'}], 'version': 1}
    config = LLMConfig('https://example.test', 'secret', 'reviewer')
    def complete(config, request):
        assert not request.capture_content
        return ChatResponse({'content': content, 'refusal': refusal}, finish,
                            {'completion_tokens': 4, 'private': 'private usage'}, 'reviewer', None)
    path = tmp_path / 'tasks.db'
    assert review.review(path, config, [candidate], complete=complete)['failed'] == 1
    with sqlite3.connect(path) as db:
        rows = list(db.iterdump())
    dump = '\n'.join(rows)
    assert error in dump
    for value in ('private output', 'private refusal', 'private input', 'private usage', 'private_finish'):
        assert value not in dump


def test_supported_contract_and_existing_human_audit(tmp_path, monkeypatch):
    from dataclasses import replace
    from backend.knowledge import publication
    from backend.knowledge.tasks import digest
    candidate = {'source': {'id': 's', 'name': 'n', 'domain': 'd', 'content': 'text'},
                 'claims': [{'id': 'c', 'conclusion': 'claim', 'quote': 'text'}], 'version': 1}
    config = LLMConfig('https://api.deepseek.com', 'secret', 'deepseek-flash')
    key = review.work_key(candidate, config)
    assert config.timeout == 120
    assert 'temperature' not in review.request(candidate, config).parameters
    contract = dict(version=2, system=review.SYSTEM, schema=review.Decisions.model_json_schema(),
                    parameters={'response_format': {'type': 'json_object'}, 'max_tokens': 16384,
                                'thinking': {'type': 'enabled'}},
                    model=config.model, endpoint=config.endpoint)
    assert key[-1] == digest(contract)
    assert review.work_key(candidate, replace(config, timeout=5, network_retries=2, max_retry_delay=1)) == key
    path = tmp_path / 'tasks.db'
    monkeypatch.setattr(publication.analysis, 'current', lambda *args: [candidate])
    legacy = dict(contract, version=1, parameters=review.PARAMETERS, timeout=config.timeout,
                  network_retries=config.network_retries, max_retry_delay=config.max_retry_delay)
    old_key = (*key[:3], digest(legacy))
    tasks = review.Tasks(path)
    status, token = tasks.claim(old_key, 60)
    record = dict(origin='model', decisions=[dict(id='c', decision='accept', reason='ok', issues=[])])
    tasks.finish(old_key, token, result=record)
    import sqlite3
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE knowledge_human_decisions (sequence INTEGER PRIMARY KEY AUTOINCREMENT, context TEXT NOT NULL, claim_id TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL, review_context TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
        db.execute('INSERT INTO knowledge_human_decisions(context,claim_id,decision,reason,actor,review_context) VALUES(?,?,?,?,?,?)',
                   (digest(candidate), 'c', 'accept', 'checked', 'human', json.dumps(old_key)))
    audit = publication.history(path)
    assert publication.published(path, config, config, []) == []
    fresh = dict(record['decisions'][0], decision='uncertain')
    def complete(config, req):
        assert req.parameters == contract['parameters'] and not req.capture_content
        return ChatResponse({'content': json.dumps({'decisions': [fresh]})}, 'stop', {}, config.model, None)
    assert review.review(path, config, [candidate], complete=complete)['committed'] == 1
    assert publication.published(path, config, config, [])[0]['content'] == 'claim'
    assert publication.history(path) == audit
    effective = publication.effective(path, candidate, {'c': fresh}, config)['c']
    assert effective['origin'] == 'human' and effective['decision'] == 'accept'
    # The restored human acceptance cannot bypass a new unresolved issue.
    entries = {'c': dict(record['decisions'][0], issues=['scope'])}
    assert not publication.effective(path, candidate, entries, config)['c']['publishable']
    assert tasks.history(old_key) == record
