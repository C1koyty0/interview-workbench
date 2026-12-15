"""验证面试工具决策、状态更新和会话生命周期。"""

import copy
import json
from datetime import timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from backend.interview import (
    sessions as interviews, eligibility as interview_eligibility, reviews as interview_reviews,
)
from backend.interview.context import FullHistoryContextBuilder
from backend.llm.transport import ChatResponse, LLMConfig
from backend.models import InterviewSession
from tests.interview.test_interviews import interview_db, reply, start, submit, tool_reply
from tests.interview.test_interview_plans import PLAN
from tests.infrastructure.test_tracing import spans


def test_decision_telemetry_links_repair_to_actual_publication(interview_db, spans, monkeypatch):
    sid, token = start()
    first = interviews.store.read(sid).messages[0]['main_question_id']
    calls = []

    def model(config, request):
        calls.append(request)
        if len(calls) == 1:
            return tool_reply('main_question', {'dimension_id': 'unknown', 'objective': '目标',
                                               'question': '不得展示'})
        return tool_reply('follow_up', {'question': '请说明负载条件'})

    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    observations = [s for s in spans.get_finished_spans()
                    if s.attributes.get('interview.request_id') == 'answer-1']
    attempts = [s for s in observations if s.name == 'interview.model_attempt']
    assert [s.attributes['interview.attempt'] for s in attempts] == [1, 2]
    assert attempts[1].attributes['interview.context.messages_chars'] > attempts[0].attributes['interview.context.messages_chars']
    assert attempts[0].attributes['interview.context.tools_chars'] > 0
    rejected = next(s for s in observations if s.name == 'interview.update_rejected')
    validated = next(s for s in observations if s.name == 'interview.update_validated')
    applied = next(s for s in observations if s.name == 'interview.update_applied')
    assert rejected.attributes['interview.applied'] is False
    assert validated.attributes['interview.applied'] is False
    assert applied.attributes['interview.applied'] is True
    assert applied.attributes['interview.tool_call_id'] == validated.attributes['interview.tool_call_id']
    assert applied.attributes['interview.main_question_id'] == first
    assert applied.attributes['interview.pending.previous_added_count'] == 0
    assert applied.attributes['interview.state.before_hash'] != applied.attributes['interview.state.after_hash']
    assert applied.attributes['interview.message_id'] == interviews.store.read(sid).messages[-1]['id']
    assert '负载条件' not in json.dumps([dict(s.attributes) for s in observations], ensure_ascii=False)


def test_late_valid_decision_is_observed_as_discarded_not_applied(interview_db, spans, monkeypatch):
    sid, token = start()

    def model(*_):
        interviews.finish_interview(sid)
        return tool_reply('follow_up', {'question': '不得登记'})

    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    observations = [s for s in spans.get_finished_spans()
                    if s.attributes.get('interview.request_id') == 'answer-1']
    assert any(s.name == 'interview.update_validated' for s in observations)
    discarded = next(s for s in observations if s.name == 'interview.update_discarded')
    assert discarded.attributes['interview.applied'] is False
    assert not any(s.name == 'interview.update_applied' for s in observations)


def state_reply(main_id, patch):
    response = tool_reply('follow_up', {'question': 'unused'})
    response.message['tool_calls'][0]['function'] = {
        'name': 'maintain_state', 'arguments': json.dumps({'main_question_id': main_id, 'patch': patch})}
    return response


def test_state_maintenance_corrects_history_with_later_answer_without_forcing_order(interview_db, monkeypatch):
    sid, token = start()
    first = interviews.store.read(sid).messages[0]['main_question_id']
    initial = iter([
        state_reply(first, {'pending_points': ['负载边界']}),
        tool_reply('follow_up', {'question': '如何验证？'}),
    ])
    monkeypatch.setattr(interviews, 'complete', lambda *_: next(initial))
    submit(sid, token)
    switch_calls = []
    def switch(config, request):
        switch_calls.append(request)
        state = interviews.store.read(sid)
        if len(switch_calls) == 1:
            return state_reply(first, {'assessment': {
                'result': 'needs_confirmation', 'summary': '仍未说明负载边界',
                'source_message_ids': [state.messages[-1]['id']]}})
        previous = state.examination['questions'][0]
        assert previous['pending_points'] == ['负载边界']
        assert previous['assessment']['result'] == 'needs_confirmation'
        return reply('讲一下新的取舍')
    monkeypatch.setattr(interviews, 'complete', switch)
    submit(sid, token, 'next')
    state = interviews.store.read(sid)
    second = state.messages[-1]['main_question_id']
    assert state.examination['questions'][0]['assessment']['result'] == 'needs_confirmation'
    calls = []
    def model(config, request):
        calls.append(request)
        if len(calls) == 1:
            latest = interviews.store.read(sid).messages[-1]
            assert latest['main_question_id'] == second
            return state_reply(first, {'pending_points': [], 'assessment': {
                'result': 'sufficient', 'summary': '后续回答补足了负载约束',
                'source_message_ids': [latest['id']]}})
        feedback = json.loads(request.messages[-1]['content'])
        assert feedback == {'ok': True, 'applied': True}
        assert request.messages[:len(calls[0].messages)] == calls[0].messages
        assert interviews.store.read(sid).examination['questions'][0]['assessment']['result'] == 'sufficient'
        return tool_reply('follow_up', {'question': '当前方案的适用条件是什么？'})
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token, 'clarification', '补充前面的问题：测试负载为100并发。')
    state = interviews.store.read(sid)
    assert state.messages[-1]['main_question_id'] == second
    assert len(state.examination['questions']) == 2
    assert state.examination['questions'][0]['assessment']['source_message_ids'] == [state.messages[-2]['id']]
    assert state.examination['questions'][0]['pending_points'] == []


def test_user_requested_end_freezes_answer_and_closing_without_question_id(interview_db, monkeypatch):
    sid, token = start()
    monkeypatch.setattr(interviews, 'complete', lambda *_: tool_reply('end', {
        'reason': 'user_requested', 'closing_text': '本次模拟面试结束。'}))
    submit(sid, token, text='我采用串行队列保证顺序，现在请结束。')
    ended = interviews.get_active(sid, None)
    assert ended['status'] == 'ended' and ended['end_reason'] == 'user_ended'
    assert ended['messages'][-2]['content'].startswith('我采用串行队列')
    assert 'question_id' not in ended['messages'][-1]
    assert interviews.store.read(sid) is None
    with interview_db() as db:
        item = db.get(InterviewSession, sid)
        assert item.examination['questions'][-1]['pending_points'] == []
        assert json.loads(item.model_protocol[-1]['content'])['ok'] is True
        assert 'reasoning_content' not in json.dumps(ended, default=str)


def test_success_waits_and_duplicate_user_request_does_not_repeat_tools(interview_db, monkeypatch):
    sid, token = start()
    calls = []
    monkeypatch.setattr(interviews, 'complete', lambda *_: calls.append(1) or reply())
    submit(sid, token)
    submit(sid, token)
    assert calls == [1]
    state = interviews.store.read(sid)
    assert len(state.examination['questions']) == 2 and len(state.messages) == 3
    assert state.protocol[-1]['role'] == 'tool'


def test_invalid_state_feedback_and_end_during_correction_stops_model(interview_db, monkeypatch):
    sid, token = start()
    calls = []
    def model(*_):
        calls.append(1)
        interviews.finish_interview(sid)
        return tool_reply('main_question', {'dimension_id': 'unknown', 'objective': '目标',
                                          'question': '不得展示'})
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    assert calls == [1]
    assert len(interviews.get_active(sid, None)['messages']) == 2


def test_end_save_failure_retains_committed_receipt_and_sweep_retries(interview_db, monkeypatch):
    sid, token = start()
    monkeypatch.setattr(interviews, 'complete', lambda *_: tool_reply('end', {
        'reason': 'user_requested', 'closing_text': '结束。'}))
    def fail(session, *_):
        if any(isinstance(item, InterviewSession) and item.status == 'ended' for item in session.dirty):
            raise RuntimeError('save failure')
    event.listen(Session, 'before_flush', fail)
    try:
        with pytest.raises(Exception) as error:
            submit(sid, token)
        assert error.value.status_code == 503
        state = interviews.store.read(sid)
        assert state.phase == 'ending' and json.loads(state.protocol[-1]['content'])['ok']
    finally:
        event.remove(Session, 'before_flush', fail)
    interviews.sweep_interviews()
    assert interviews.get_active(sid, None)['status'] == 'ended'


def test_next_turn_replaces_only_runtime_snapshot_and_keeps_feedback(interview_db):
    sid, token = start()
    submit(sid, token)
    state = interviews.store.read(sid)
    first = FullHistoryContextBuilder().build(state, interviews.utcnow())
    submit(sid, token, 'next')
    state = interviews.store.read(sid)
    second = FullHistoryContextBuilder().build(state, interviews.utcnow() + timedelta(minutes=61))
    assert first.messages[0] == second.messages[0]
    users = [m for m in second.messages if m['role'] == 'user']
    assert '<runtime_state>' not in users[0]['content']
    assert users[-1]['content'].count('<runtime_state>') == 1
    assert len([m for m in second.messages if m['role'] == 'tool']) == 3


def test_semantic_eligibility_is_shared_and_not_inferred_from_adjacency(interview_db, monkeypatch):
    from backend.prompts.loader import published
    sid, token = start()
    submit(sid, token, 'one', '先说明回答，接着请求结束')
    submit(sid, token, 'two', '请结束')
    interviews.finish_interview(sid)
    with interview_db() as db:
        data = copy.deepcopy(db.get(InterviewSession, sid).review['input'])
    first = data['messages'][0]['question_id']
    monkeypatch.setattr(interview_eligibility, 'complete', lambda *_: ChatResponse({
        'content': json.dumps({'answered_question_ids': [first]})}, 'stop', {}, 'test', None))
    ids = interview_eligibility.classify_evidence(data, LLMConfig('https://test', 'test'),
                                               published('interview-review-eligibility').model_dump())
    data['answered_question_ids'] = ids
    assert interview_reviews.answered_questions(data) == {first}
    result = interview_reviews.validate_result('questions', {
        'question_reviews': [{'question_id': first, 'review': '后续说明已补足。'}]}, data)
    assert len(result['question_reviews']) == 1


def test_deepseek_thinking_parameters_do_not_apply_to_other_providers():
    from backend.interview.model import turn_parameters
    assert turn_parameters(LLMConfig('https://api.deepseek.com/v1', 'test', 'deepseek-flash')) == {
        'thinking': {'type': 'enabled'}, 'reasoning_effort': 'high'}
    assert turn_parameters(LLMConfig('https://example.com/v1', 'test', 'deepseek-flash')) == {}


def test_wrong_dimension_feedback_repairs_without_registering_rejected_question(interview_db, monkeypatch):
    sid, token = start()
    calls = []
    def model(config, request):
        calls.append(request)
        if len(calls) == 1:
            return tool_reply('main_question', {'dimension_id': '不存在的维度', 'objective': '错误目标',
                                              'question': '不得登记的问题'})
        feedback = json.loads(request.messages[-1]['content'])
        assert 'state' not in feedback and feedback['applied'] is False
        assert 'dimension_id' in feedback['error']
        return tool_reply('follow_up', {'question': '请说明负载条件'})
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    state = interviews.store.read(sid)
    assert len(calls) == 2 and len(state.examination['questions']) == 1
    assert [m['content'] for m in state.messages][-1] == '请说明负载条件'
    assert len(state.messages) == 3


def test_replayed_tool_id_cannot_register_a_second_question(interview_db, monkeypatch):
    sid, token = start()
    state = interviews.store.read(sid)
    replay = ChatResponse(state.protocol[0], 'tool_calls', {}, 'test', None)
    monkeypatch.setattr(interviews, 'complete', lambda *_: replay)
    submit(sid, token)
    state = interviews.store.read(sid)
    assert state.error and len(state.examination['questions']) == 1 and len(state.messages) == 2


def test_committed_state_survives_later_failure_and_retry(interview_db, monkeypatch):
    from backend.llm.transport import LLMError

    sid, token = start()
    first = interviews.store.read(sid).messages[0]['main_question_id']
    calls = []
    def model(*_):
        calls.append(1)
        if len(calls) == 1:
            return state_reply(first, {'pending_points': ['负载边界']})
        raise LLMError('timeout')
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    state = interviews.store.read(sid)
    assert state.error and len(state.messages) == 2
    assert state.examination['questions'][0]['pending_points'] == ['负载边界']
    assert json.loads(state.protocol[-1]['content']) == {'ok': True, 'applied': True}
    committed_call = state.protocol[-1]['tool_call_id']
    def retry(config, request):
        assert sum(m.get('tool_call_id') == committed_call for m in request.messages) == 1
        return tool_reply('follow_up', {'question': '当时的负载是多少？'})
    monkeypatch.setattr(interviews, 'complete', retry)
    submit(sid, token)
    state = interviews.store.read(sid)
    assert state.error is None and len(state.messages) == 3
    assert state.examination['questions'][0]['pending_points'] == ['负载边界']


def test_state_edits_are_atomic_and_operation_budget_stops_loop(interview_db, monkeypatch):
    from backend.interview.tool_loop import MAX_OPERATIONS

    sid, token = start()
    first = interviews.store.read(sid).messages[0]['main_question_id']
    calls = []
    def model(config, request):
        calls.append(request)
        if len(calls) == 1:
            return state_reply(first, {'pending_points': ['不得部分写入'], 'assessment': {
                'result': 'sufficient', 'summary': '错误来源', 'source_message_ids': ['not-a-message']}})
        if len(calls) == 2:
            assert interviews.store.read(sid).examination['questions'][0]['pending_points'] == []
            assert json.loads(request.messages[-1]['content'])['applied'] is False
        return state_reply(first, {'pending_points': ['待确认']})
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    state = interviews.store.read(sid)
    assert len(calls) == MAX_OPERATIONS + 1
    assert '操作预算' in state.error and len(state.messages) == 2
    assert state.examination['questions'][0]['pending_points'] == ['待确认']
    assert 'assessment' not in state.examination['questions'][0]


def test_late_state_edit_cannot_publish_after_user_ends(interview_db, spans, monkeypatch):
    sid, token = start()
    first = interviews.store.read(sid).messages[0]['main_question_id']
    def model(*_):
        interviews.finish_interview(sid)
        return state_reply(first, {'pending_points': ['不得登记']})
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    with interview_db() as db:
        item = db.get(InterviewSession, sid)
        assert item.examination['questions'][0]['pending_points'] == []
    observations = [s for s in spans.get_finished_spans()
                    if s.attributes.get('interview.request_id') == 'answer-1']
    assert any(s.name == 'interview.update_discarded' for s in observations)
    assert not any(s.name == 'interview.update_applied' for s in observations)


def test_registered_tool_runs_and_continues_without_loop_changes(interview_db, monkeypatch):
    from typing import ClassVar
    from pydantic import TypeAdapter
    from backend.interview import updates
    from backend.llm.tools import ToolRegistry

    sid, token = start()

    class CountQuestions(updates.StrictModel):
        status: ClassVar[str] = 'count_questions'

    def count(args, state, make_message):
        return {'count': len(state.examination['questions'])}

    tool = updates.InterviewTool('count_questions', '问题数', TypeAdapter(CountQuestions), count)
    monkeypatch.setattr(updates, 'TOOLS', ToolRegistry(*updates.TOOLS, tool))
    seen = []

    def model(config, request):
        seen.append(request)
        assert request.parameters['tools'][-1] == tool.definition()
        if len(seen) == 1:
            response = reply('unused')
            response.message['tool_calls'][0]['function'] = {'name': tool.name, 'arguments': '{}'}
            return response
        assert json.loads(request.messages[-1]['content']) == {'count': 1}
        return tool_reply('follow_up', {'question': '如何验证？'})

    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    assert len(seen) == 2
    assert interviews.store.read(sid).messages[-1]['content'] == '如何验证？'


def test_planned_knowledge_binding_is_private_and_validated(interview_db, monkeypatch):
    sid, token = start()
    state = interviews.store.read(sid)
    state.plan['questions'][0]['knowledge_ids'] = ['internal-topic']
    interviews.store.write(state)
    requests = []

    def model(config, request):
        requests.append(request)
        return tool_reply('main_question', {
            'dimension_id': PLAN['dimensions'][0]['dimension'], 'objective': '验证技术取舍',
            'question': '当时有哪些可选方案？', 'plan_ref': 'P2' if len(requests) == 1 else 'P1',
        })

    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    assert len(requests) == 2
    assert 'internal-topic' not in str(requests) and 'P1' in str(requests[0].messages)
    state = interviews.store.read(sid)
    assert len(state.examination['questions']) == 2
    assert state.examination['questions'][-1]['knowledge_ids'] == ['internal-topic']
    assert 'internal-topic' not in str(state.messages)
    interviews.finish_interview(sid)
    assert 'internal-topic' not in str(interviews.get_active(sid, None))
    assert 'internal-topic' not in str(interviews.history())
    with interview_db() as db:
        item = db.get(InterviewSession, sid)
        assert item.examination['questions'][-1]['knowledge_ids'] == ['internal-topic']
