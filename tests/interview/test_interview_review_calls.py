"""Core review repair boundaries, with no live model calls."""

import json

import pytest

from backend.interview import review_calls as calls
from backend.llm.transport import ChatRequest, ChatResponse, LLMConfig, LLMError


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(calls, 'record_failure', lambda **_: None)
    return LLMConfig('https://test.example', 'test-key', 'model'), ChatRequest([
        {'role': 'system', 'content': 'Review the frozen answers.'},
        {'role': 'user', 'content': 'Frozen evidence'},
    ], {'max_tokens': 16384})


def answer(content):
    return ChatResponse({'role': 'assistant', 'content': json.dumps(content),
                         'reasoning_content': 'private synthetic reasoning'}, 'stop', {}, 'model', None)


def test_review_repair_receives_previous_output_and_specific_failure(setup):
    config, request = setup
    seen, saved = [], []
    def validate(value):
        if value.get('question_id') != 'q1':
            raise calls.ValidationFeedback('question_id: unknown reference q2; expected q1')
        return value
    def model(_, current):
        seen.append(current)
        if len(seen) == 1:
            return answer({'question_id': 'q2'})
        assert json.loads(current.messages[-2]['content']) == {'question_id': 'q2'}
        assert current.messages[-2]['reasoning_content'] == 'private synthetic reasoning'
        assert 'unknown reference q2' in current.messages[-1]['content']
        return answer({'question_id': 'q1'})
    result, _ = calls.call_review(config, request, validate, complete_fn=model, on_failure=saved.append)
    assert result == {'question_id': 'q1'} and len(seen) == 2
    assert len(saved) == 1 and saved[0]['category'] == 'validation_failed'
    assert len(request.messages) == 2


def test_repair_is_bounded_and_manual_retry_preserves_last_feedback(setup):
    config, request = setup
    seen, saved = [], []
    def reject(_):
        raise calls.ValidationFeedback('dimensions[0].question_ids: missing q1')
    def invalid(_, current):
        seen.append(current)
        return answer({'dimensions': []})
    with pytest.raises(calls.ReviewCallError) as failure:
        calls.call_review(config, request, reject, complete_fn=invalid, on_failure=saved.append)
    assert len(seen) == calls.MAX_ATTEMPTS == 3
    assert len(saved) == 3
    snapshot = failure.value.repair_state
    def repaired(_, current):
        assert current.messages == snapshot['messages']
        assert 'missing q1' in current.messages[-1]['content']
        return answer({'fixed': True})
    result, _ = calls.call_review(config, request, lambda value: value, complete_fn=repaired,
                                  previous_attempt=snapshot)
    assert result == {'fixed': True}


@pytest.mark.parametrize('kind', ['input_conflict', 'transport', 'filtered'])
def test_unrepairable_failure_does_not_repeat_model_request(setup, kind):
    config, request = setup
    seen = []
    def model(*_):
        seen.append(1)
        if kind == 'transport':
            raise LLMError('timeout')
        if kind == 'filtered':
            return ChatResponse({'role': 'assistant', 'content': ''}, 'content_filter', {}, 'model', None)
        return answer({'input_issue': {'reason': 'q1 is only an end request', 'question_ids': ['q1']}})
    def validate(value):
        raise calls.ReviewInputConflict(json.dumps(value['input_issue']))
    with pytest.raises(calls.ReviewCallError) as failure:
        calls.call_review(config, request, validate, complete_fn=model)
    assert seen == [1]
    assert failure.value.category == ('input_conflict' if kind == 'input_conflict' else
                                       'request_failed' if kind == 'transport' else 'invalid_response')


def test_repair_context_limit_and_persistence_failure_stop_further_requests(setup, monkeypatch):
    config, request = setup
    seen = []
    monkeypatch.setattr(calls, 'MAX_CONTEXT_CHARS', 250)
    def model(*_):
        seen.append(1)
        return answer({'review': 'x' * 250})
    def reject(_):
        raise calls.ValidationFeedback('review: evidence reference missing')
    with pytest.raises(calls.ReviewCallError) as failure:
        calls.call_review(config, request, reject, complete_fn=model)
    assert seen == [1] and failure.value.category == 'context_budget'
    monkeypatch.setattr(calls, 'MAX_CONTEXT_CHARS', 180000)
    def save(_):
        raise RuntimeError('database unavailable')
    with pytest.raises(RuntimeError, match='database unavailable'):
        calls.call_review(config, request, reject, complete_fn=model, on_failure=save)
    assert seen == [1, 1]
