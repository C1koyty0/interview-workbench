"""验证结束快照、分组点评和子任务重试。"""

import copy
import json
from threading import Barrier

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import api
from backend.interview import reviews as reviews, sessions as interviews
from backend.llm.transport import ChatResponse, LLMConfig
from backend.models import InterviewSession
from tests.interview.test_interviews import interview_db, start, submit


@pytest.fixture
def review_db(interview_db, monkeypatch):
    from backend.interview import eligibility as interview_eligibility
    monkeypatch.setattr(interview_eligibility, 'complete', lambda config, request: ChatResponse(
        {'content': json.dumps({'answered_question_ids': sorted(reviews.answered_questions(
            json.loads(request.messages[1]['content'])))})}, 'stop', {}, 'test', None))
    monkeypatch.setattr(reviews, 'SessionLocal', interview_db)
    monkeypatch.setattr(reviews, 'configured_llm', lambda: LLMConfig('https://test.example', 'test', 'model'))
    return interview_db


def ended(*, grouped=False):
    sid, token = start()
    submit(sid, token, 'one')
    submit(sid, token, 'two')
    interviews.finish_interview(sid)
    if not grouped:
        # These tests exercise the persisted, pre-grouping review contract.
        from backend.prompts.loader import published
        with reviews.SessionLocal.begin() as db:
            item = db.get(InterviewSession, sid)
            old = item.review
            context = {key: value for key, value in old['input']['context'].items() if key != 'examination'}
            prompts = {name: published(prompt).model_dump(mode='json') for name, prompt in (
                ('assessment', 'interview-assessment'), ('questions', 'interview-question-review'))}
            item.review = reviews.frozen_review(old['input']['plan'], old['input']['messages'], context, prompts)
    return sid


def output(name, data):
    ids = sorted(reviews.answered_questions(data))
    if name == 'questions':
        return {'question_reviews': [{'question_id': qid, 'review': '建议补充基准测试。'} for qid in ids]}
    return {'overall_review': '有实践经验，建议补充量化结果。', 'dimensions': [
        {'dimension': row['dimension'], 'question_ids': ids if i == 0 else [],
         'score': 7.5 if i == 0 else None, 'review': '验证方法清楚。' if i == 0 else None}
        for i, row in enumerate(data['plan']['dimensions'])]}


def mock_model(monkeypatch, failure=None, barrier=None):
    calls = []
    def model(config, request):
        data = json.loads(request.messages[1]['content'])
        name = 'questions' if '返回 question_reviews' in request.messages[0]['content'] else 'assessment'
        calls.append(name)
        if barrier:
            barrier.wait(timeout=5)
        if name == failure:
            raise RuntimeError('secret upstream body')
        return ChatResponse({'content': json.dumps(output(name, data))}, 'stop', {}, 'model', None)
    monkeypatch.setattr(reviews, 'complete', model)
    return calls


def test_parallel_review_frozen_input_and_public_privacy(review_db, monkeypatch):
    sid = ended()
    calls = mock_model(monkeypatch, barrier=Barrier(2))
    reviews.process_review(sid)
    result = interviews.get_active(sid, None)
    assert result['review_status'] == 'complete'
    assert sorted(calls) == ['assessment', 'questions']
    grade = result['review']['tasks']['assessment']['result']
    assert grade['overall_score'] == 7.5
    assert all(row['score'] is None for row in grade['dimensions'][1:])
    assert set(result['review']) == {'tasks'}
    assert 'question_ids' not in json.dumps(grade)
    reviews.process_review(sid)
    assert len(calls) == 2
    with review_db() as db:
        assert db.get(InterviewSession, sid).review['input']['messages'] == result['messages']


@pytest.mark.parametrize('failure', ['assessment', 'questions'])
def test_partial_retry_preserves_success_and_is_idempotent(review_db, monkeypatch, failure):
    sid = ended()
    mock_model(monkeypatch, failure=failure)
    reviews.process_review(sid)
    result = interviews.get_active(sid, None)
    assert result['review_status'] == 'failed'
    success = 'questions' if failure == 'assessment' else 'assessment'
    saved = copy.deepcopy(result['review']['tasks'][success])
    calls = mock_model(monkeypatch)
    reviews.retry_review(sid)
    reviews.retry_review(sid)
    reviews.process_review(sid)
    reviews.process_review(sid)
    result = interviews.get_active(sid, None)
    assert calls == [failure] and result['review_status'] == 'complete'
    assert result['review']['tasks'][success] == saved


def test_skipped_reviews_cannot_retry_or_call_model(review_db, monkeypatch):
    sid, token = start()
    submit(sid, token)
    interviews.finish_interview(sid)
    monkeypatch.setattr(reviews, 'complete', lambda *_: pytest.fail('skipped model call'))
    reviews.process_review(sid)
    with pytest.raises(HTTPException):
        reviews.retry_review(sid)


@pytest.mark.parametrize('score', [True, -1, 11, float('nan'), float('inf'), '8', None])
def test_reject_invalid_scores(review_db, score):
    sid = ended()
    with review_db() as db:
        data = db.get(InterviewSession, sid).review['input']
    value = output('assessment', data)
    value['dimensions'][0]['score'] = score
    with pytest.raises(ValueError):
        reviews.validate_result('assessment', value, data)


def test_unexamined_and_reference_validation(review_db):
    sid = ended()
    with review_db() as db:
        data = db.get(InterviewSession, sid).review['input']
    value = output('assessment', data)
    for row in value['dimensions']:
        row.update(question_ids=[], score=None, review=None)
    result = reviews.validate_result('assessment', value, data)
    assert result['overall_score'] is None and result['score_reason']
    value['dimensions'][0]['score'] = 0
    with pytest.raises(ValueError):
        reviews.validate_result('assessment', value, data)
    value = output('questions', data)
    value['question_reviews'][0]['question_id'] = 'invented'
    with pytest.raises(ValueError):
        reviews.validate_result('questions', value, data)
    data['messages'][0]['content'] = 'x' * 180001
    with pytest.raises(ValueError, match='context_budget'):
        reviews.request_for('assessment', data)


def test_restart_requires_manual_retry_preserves_completed_task(review_db, monkeypatch):
    sid = ended()
    mock_model(monkeypatch, failure='questions')
    reviews.process_review(sid)
    reviews.retry_review(sid)
    with review_db.begin() as db:
        interviews.interrupt_interviews(db)
    result = interviews.get_active(sid, None)
    assert result['review_status'] == 'failed'
    assert result['review']['tasks']['assessment']['status'] == 'complete'
    assert result['review']['tasks']['questions']['status'] == 'failed'


def test_history_pagination_and_no_active_discovery(review_db):
    sid, token = start()
    client = TestClient(api.app)
    assert client.get('/api/interviews').json()['items'] == []
    interviews.finish_interview(sid)
    result = client.get('/api/interviews?limit=1').json()
    assert result['items'][0]['id'] == sid and not result['has_more']
    assert set(result['items'][0]).isdisjoint({'messages', 'review', 'access_token', 'plan'})
    assert client.get('/api/interviews?offset=1').json()['items'] == []
    assert client.get('/api/interviews?limit=0').status_code == 422
    assert client.post(f'/api/interviews/{sid}/review/retry').status_code == 409


def test_dispatcher_runs_queued_review_after_persistence(review_db, monkeypatch):
    from threading import Event
    saved = Event()
    sid = ended()
    original = reviews.process_review
    mock_model(monkeypatch)
    def process(session_id):
        try:
            original(session_id)
        finally:
            saved.set()
    monkeypatch.setattr(reviews, 'process_review', process)
    reviews.dispatch_reviews()
    assert saved.wait(5)
    assert interviews.get_active(sid, None)['review_status'] == 'complete'


def test_concurrent_claim_and_invalid_json(review_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    sid = ended()
    calls = []
    def invalid(*_):
        calls.append(1)
        return ChatResponse({'content': 'not JSON'}, 'stop', {}, 'model', None)
    monkeypatch.setattr(reviews, 'complete', invalid)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: reviews.process_review(sid), range(3)))
    assert len(calls) == 6
    result = interviews.get_active(sid, None)
    assert result['review_status'] == 'failed'
    assert all(task['result'] is None for task in result['review']['tasks'].values())


def test_review_retry_uses_frozen_templates_after_registry_release(review_db, monkeypatch):
    sid = ended()
    with review_db() as db:
        prompts = copy.deepcopy(db.get(InterviewSession, sid).review['prompts'])
    mock_model(monkeypatch, failure='questions')
    reviews.process_review(sid)
    monkeypatch.setattr(reviews, 'load_prompt', lambda *_: pytest.fail('must use frozen version'))
    mock_model(monkeypatch)
    reviews.retry_review(sid)
    reviews.process_review(sid)
    with review_db() as db:
        row = db.get(InterviewSession, sid)
        assert row.review_status == 'complete'
        assert row.review['prompts'] == prompts
        assert row.review['tasks']['questions']['prompt_version'] == prompts['questions']['version']


def test_legacy_review_retry_has_legacy_reference_not_current_phoenix(review_db, monkeypatch):
    sid = ended()
    with review_db.begin() as db:
        row = db.get(InterviewSession, sid)
        value = copy.deepcopy(row.review)
        value.pop('prompts')
        value['input']['context'].pop('examination', None)
        row.review = value
    monkeypatch.setattr(reviews, 'load_prompt', lambda *_: pytest.fail('legacy must not impersonate Phoenix'))
    mock_model(monkeypatch)
    reviews.process_review(sid)
    with review_db() as db:
        prompts = db.get(InterviewSession, sid).review['prompts']
        assert all(p['supplier'] == 'legacy' and p['source'] == 'legacy' for p in prompts.values())


def grouped_model(monkeypatch, *, failure=None, barrier=None):
    calls = []
    def model(config, request):
        data = json.loads(request.messages[1]['content'])
        assert config.timeout == 240 and request.parameters['max_tokens'] == 16384
        if 'main_question' in data:
            group = data['main_question']
            gid = group['main_question_id']
            calls.append(gid)
            if barrier:
                barrier.wait(timeout=5)
            if gid == failure:
                raise RuntimeError('synthetic upstream failure')
            # Complete dialogue remains available for later, cross-group clarification.
            sources = [m['id'] for m in data['messages'] if m['role'] == 'user']
            result = {'main_question_id': gid, 'review': '初次未展开的约束已经在后续澄清中补足。',
                      'evidence': [{'summary': '候选人解释了约束。', 'source_message_ids': sources}],
                      'resolved_points': [{'summary': '后续补足。', 'source_message_ids': sources[-1:]}],
                      'pending_points': []}
        else:
            calls.append('assessment')
            assert len(data['main_question_reviews']) == 2
            assert all(row['resolved_points'] for row in data['main_question_reviews'])
            result = output('assessment', data)
        return ChatResponse({'content': json.dumps(result), 'reasoning_content': 'private'}, 'stop', {}, 'model', None)
    monkeypatch.setattr(reviews, 'complete', model)
    return calls


def test_grouped_review_parallel_main_questions_then_summary_and_private_evidence(review_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    sid = ended(grouped=True)
    calls = grouped_model(monkeypatch, barrier=Barrier(2))
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: reviews.process_review(sid), range(3)))
    public = interviews.get_active(sid, None)
    assert public['review_status'] == 'complete'
    assert len(calls) == 3 and calls[-1] == 'assessment'
    rows = public['review']['tasks']['questions']['result']['main_question_reviews']
    assert len(rows) == 2 and all(set(row) == {'main_question_id', 'review'} for row in rows)
    assert 'source_message_ids' not in json.dumps(public['review'])
    assert 'private' not in json.dumps(public['review'])
    with review_db() as db:
        saved = db.get(InterviewSession, sid).review
        assert len(saved['input']['main_question_groups']) == 3
        assert len(saved['main_questions']) == 2
        assert all(child['result']['resolved_points'] for child in saved['main_questions'].values())
    reviews.process_review(sid)
    assert len(calls) == 3


def test_grouped_partial_failure_retries_only_failed_child_and_defers_summary(review_db, monkeypatch):
    sid = ended(grouped=True)
    with review_db() as db:
        saved = db.get(InterviewSession, sid).review
        first = saved['input']['main_question_groups'][0]['main_question_id']
    calls = grouped_model(monkeypatch, failure=first)
    reviews.process_review(sid)
    failed = interviews.get_active(sid, None)
    assert failed['review_status'] == 'failed' and 'assessment' not in calls
    completed = failed['review']['tasks']['questions']['result']['main_question_reviews']
    assert len(completed) == 1
    calls = grouped_model(monkeypatch)
    reviews.retry_review(sid)
    reviews.retry_review(sid)
    reviews.process_review(sid)
    assert calls == [first, 'assessment']
    assert interviews.get_active(sid, None)['review_status'] == 'complete'


def test_grouping_keeps_follow_up_answers_and_summary_rejects_other_dimension_evidence():
    from backend.interview.review_groups import group_questions, validate_summary_references
    data = {'messages': [
        {'id': 'q1', 'role': 'assistant', 'question_id': 'q1', 'kind': 'main_question', 'main_question_id': 'm1', 'content': '问题'},
        {'id': 'a1', 'role': 'user', 'main_question_id': 'm1', 'content': '初答'},
        {'id': 'f1', 'role': 'assistant', 'question_id': 'f1', 'kind': 'follow_up', 'main_question_id': 'm1', 'content': '追问'},
        {'id': 'a2', 'role': 'user', 'main_question_id': 'm1', 'content': '补足'},
        {'id': 'q2', 'role': 'assistant', 'question_id': 'q2', 'kind': 'main_question', 'main_question_id': 'm2', 'content': '另题'},
        {'id': 'a3', 'role': 'user', 'main_question_id': 'm2', 'content': '回答'},
    ], 'answered_question_ids': ['q1', 'f1', 'q2']}
    data['main_question_groups'] = group_questions(data['messages'], {'questions': [
        {'id': 'm1', 'dimension_id': '维度一', 'objective': '目标一', 'question': '问题'},
        {'id': 'm2', 'dimension_id': '维度二', 'objective': '目标二', 'question': '另题'}]})
    turns = data['main_question_groups'][0]['turns']
    assert [turn['question']['id'] for turn in turns] == ['q1', 'f1']
    assert [turn['answers'][0]['id'] for turn in turns] == ['a1', 'a2']
    assert turns[1]['answers'][0]['sequence'] == 3
    with pytest.raises(ValueError, match='该维度'):
        validate_summary_references({'dimensions': [{'dimension': '维度一', 'question_ids': ['q2']}]}, data)


def test_input_conflict_rechecks_eligibility_only_on_manual_retry_and_drops_invalid_group(review_db, monkeypatch):
    from backend.interview import eligibility as interview_eligibility
    sid = ended(grouped=True)
    with review_db() as db:
        groups = db.get(InterviewSession, sid).review['input']['main_question_groups']
    first, second = groups[:2]
    selected = [first['turns'][0]['question']['question_id'], second['turns'][0]['question']['question_id']]
    eligibility_calls = []
    def qualify(*_):
        eligibility_calls.append(1)
        ids = selected if len(eligibility_calls) == 1 else selected[1:]
        return ChatResponse({'content': json.dumps({'answered_question_ids': ids})}, 'stop', {}, 'model', None)
    monkeypatch.setattr(interview_eligibility, 'complete', qualify)
    calls = grouped_model(monkeypatch)
    base_model = reviews.complete
    def model(config, request):
        data = json.loads(request.messages[1]['content'])
        if data.get('main_question', {}).get('main_question_id') == first['main_question_id']:
            calls.append('conflict')
            return ChatResponse({'content': json.dumps({'input_issue': {
                'reason': '该题只有结束意图', 'question_ids': selected[:1]}})}, 'stop', {}, 'model', None)
        if 'main_question_reviews' in data:
            calls.append('assessment')
            assert len(data['main_question_reviews']) == 1
            return ChatResponse({'content': json.dumps(output('assessment', data))}, 'stop', {}, 'model', None)
        return base_model(config, request)
    monkeypatch.setattr(reviews, 'complete', model)
    reviews.process_review(sid)
    assert len(eligibility_calls) == 1 and calls.count('conflict') == 1
    with review_db() as db:
        saved = db.get(InterviewSession, sid).review
        assert saved['eligibility_conflict']
        assert '该题只有结束意图' in saved['main_questions'][first['main_question_id']]['repair']['error']
    reviews.retry_review(sid)
    pending = interviews.get_active(sid, None)
    assert pending['review']['tasks']['questions']['result']['main_question_reviews'] == []
    reviews.process_review(sid)
    result = interviews.get_active(sid, None)
    assert result['review_status'] == 'complete' and len(eligibility_calls) == 2
    assert sorted(calls[:-1]) == sorted(['conflict', second['main_question_id']]) and calls[-1] == 'assessment'
    assert len(result['review']['tasks']['questions']['result']['main_question_reviews']) == 1
