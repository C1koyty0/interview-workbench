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
