"""验证从创建到结束的面试接口、计时和请求去重。"""

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend import api, db as database
from backend.interview import plans as plans, sessions as interviews
from backend.db import Base
from backend.interview.context import FullHistoryContextBuilder
from backend.interview.state import MemoryInterviewStateStore
from backend.llm.transport import ChatResponse, LLMConfig
from backend.models import InterviewPlan, InterviewSession, ResumeVersion
from tests.interview.test_interview_plans import ANALYSIS, CONTENT, PLAN, model_reply


@pytest.fixture
def interview_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'interview.db'}", connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database.sqlite_pragmas)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    for module in (api, interviews, plans):
        monkeypatch.setattr(module, 'SessionLocal', sessions)
    monkeypatch.setattr(interviews, 'store', MemoryInterviewStateStore())
    cfg = lambda: LLMConfig('https://model.example', 'test-key', 'test-model')
    monkeypatch.setattr(plans, 'configured_llm', cfg)
    monkeypatch.setattr(interviews, 'configured_llm', cfg)
    monkeypatch.setattr(plans, 'complete', model_reply)
    monkeypatch.setattr(interviews, 'complete', lambda *_: reply())
    with sessions.begin() as db:
        db.add(ResumeVersion(id=1, filename='test.md', content=CONTENT, content_hash='hash', status='complete',
                             analysis=ANALYSIS, analysis_schema_version=2))
    yield sessions
    engine.dispose()


def tool_reply(status, extra):
    import uuid
    return ChatResponse({'content': None, 'reasoning_content': 'synthetic reasoning', 'tool_calls': [{
        'id': str(uuid.uuid4()), 'type': 'function',
        'function': {'name': 'advance', 'arguments': json.dumps({'status': status, 'extra': extra})},
    }]}, 'tool_calls', {}, 'test', None)


def reply(text='请介绍一次性能优化和你的个人贡献。', finished=False):
    if finished:
        return tool_reply('end', {'reason': 'agent_decided', 'closing_text': text})
    return tool_reply('main_question', {'dimension_id': PLAN['dimensions'][0]['dimension'],
                                       'objective': '工程验证', 'question': text})


def start(enter=True):
    result, schedule = interviews.create_interview(1, 'start-request')
    assert schedule
    token = result['access_token']
    interviews.prepare_interview(result['id'])
    if enter:
        interviews.enter_interview(result['id'], token)
    return result['id'], token


def submit(sid, token, rid='answer-1', text='我负责缓存设计，并在固定负载下验证延迟。'):
    result, schedule = interviews.submit_answer(sid, token, rid, text)
    if schedule:
        interviews.generate_turn(sid, rid)
    return result


def test_full_text_flow_and_opening_counts_once(interview_db):
    client = TestClient(api.app)
    response = client.post('/api/interviews', json={'resume_id': 1, 'request_id': 'start-request'})
    assert response.status_code == 202
    item = response.json()
    sid, token = item['id'], item['access_token']
    headers = {'X-Interview-Token': token}
    ready = client.get(f'/api/interviews/{sid}', headers=headers).json()
    assert ready['status'] == 'ready' and ready['started_at'] is None and ready['rounds'] == 0
    active = client.post(f'/api/interviews/{sid}/enter', headers=headers).json()
    assert active['status'] == 'active' and active['rounds'] == 1
    assert active['messages'][0]['question_id']
    entered_again = client.post(f'/api/interviews/{sid}/enter', headers=headers).json()
    assert active['started_at'] == entered_again['started_at']
    for index in range(2):
        answer = client.post(f'/api/interviews/{sid}/answers', headers=headers,
                             json={'request_id': f'answer-{index}', 'text': f'我负责第{index}项优化。'})
        assert answer.status_code == 202
    ended = client.post(f'/api/interviews/{sid}/end', headers=headers).json()
    assert ended['status'] == 'ended' and ended['end_reason'] == 'user_ended'
    assert ended['rounds'] == 3 and len(ended['messages']) == 5
    assert ended['review_status'] == 'queued'
    assert interviews.store.read(sid) is None
    assert set(ended).isdisjoint({'plan', 'source', 'access_token', 'plan_id'})
    with interview_db() as db:
        record = db.get(InterviewSession, sid)
        assert record.transcript == ended['messages']
        assert record.plan_id


def test_preparation_not_timed_and_active_transcript_only_in_memory(interview_db, monkeypatch):
    sid, token = start(enter=False)
    assert interviews.get_active(sid, token)['status'] == 'ready'
    with interview_db() as db:
        record = db.get(InterviewSession, sid)
        assert record.started_at is None and record.transcript is None
    now = datetime(2026, 11, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(interviews, 'utcnow', lambda: now)
    entered = interviews.enter_interview(sid, token)
    assert entered['started_at'] == now and entered['deadline_at'] == now + timedelta(minutes=90)
    submit(sid, token)
    with interview_db() as db:
        assert db.get(InterviewSession, sid).transcript is None
    assert interviews.finish_interview(sid)['rounds'] == 2


def test_no_active_recovery_without_page_token(interview_db):
    sid, token = start()
    with pytest.raises(HTTPException) as error:
        interviews.get_active(sid, None)
    assert error.value.status_code == 403
    assert interviews.get_active(sid, token)['status'] == 'active'
    with pytest.raises(HTTPException):
        interviews.create_interview(1, 'other-request')
    replay, schedule = interviews.create_interview(1, 'start-request')
    assert replay['id'] == sid and not schedule


def test_duplicate_answer_and_retry_do_not_add_rounds(interview_db, monkeypatch):
    sid, token = start()
    count = []
    def model(*_):
        count.append(1)
        if len(count) == 1:
            raise RuntimeError('private details')
        return reply('你如何验证这个结论？')
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    failed = interviews.get_active(sid, token)
    assert failed['rounds'] == 2 and len(failed['messages']) == 2 and failed['error']
    with pytest.raises(HTTPException):
        interviews.submit_answer(sid, token, 'other', '不同回答')
    submit(sid, token)
    retried = interviews.get_active(sid, token)
    assert retried['rounds'] == 2 and len(retried['messages']) == 3 and retried['error'] is None
    submit(sid, token)
    assert len(count) == 2
    with pytest.raises(HTTPException):
        interviews.submit_answer(sid, token, 'answer-1', '改变同一请求的内容')


def test_concurrent_turns_only_call_model_once(interview_db, monkeypatch):
    sid, token = start()
    _, schedule = interviews.submit_answer(sid, token, 'one', '回答一')
    assert schedule
    with pytest.raises(HTTPException):
        interviews.submit_answer(sid, token, 'two', '回答二')
    calls = []
    monkeypatch.setattr(interviews, 'complete', lambda *_: calls.append(1) or reply())
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: interviews.generate_turn(sid, 'one'), range(3)))
    assert calls == [1]
    assert interviews.get_active(sid, token)['rounds'] == 2


@pytest.mark.parametrize('minutes,ends', [(29, False), (30, True), (59, True), (60, True)])
def test_normal_end_and_soft_limit_context(interview_db, monkeypatch, minutes, ends):
    sid, token = start()
    state = interviews.store.read(sid)
    now = state.started_at + timedelta(minutes=minutes)
    monkeypatch.setattr(interviews, 'utcnow', lambda: now)
    requests = []
    monkeypatch.setattr(interviews, 'complete', lambda _config, request: requests.append(request) or reply('感谢参加面试。', True))
    submit(sid, token)
    result = interviews.get_active(sid, token)
    assert (result['status'] == 'ended') == ends
    system = requests[0].messages[0]['content']
    assert ('已超过60分钟' in requests[0].messages[-1]['content']) == (minutes >= 60)
    assert [m['role'] for m in requests[0].messages] == ['system', 'assistant', 'tool', 'user']
    assert 'source_point_refs' in system


def test_hard_deadline_sweeps_without_browser_or_new_requests(interview_db, monkeypatch):
    sid, token = start()
    deadline = interviews.store.read(sid).deadline_at
    monkeypatch.setattr(interviews, 'utcnow', lambda: deadline)
    interviews.sweep_interviews()
    result = interviews.get_active(sid, None)
    assert result['status'] == 'ended' and result['end_reason'] == 'time_limit'
    assert result['review_status'] == 'skipped' and result['review_reason'] == 'insufficient_rounds'
    assert interviews.store.read(sid) is None


@pytest.mark.parametrize('end_reason', ['user_ended', 'time_limit'])
def test_end_during_model_call_discards_late_reply(interview_db, monkeypatch, end_reason):
    sid, token = start()
    entered, release = Event(), Event()
    def slow(*_):
        entered.set()
        assert release.wait(5)
        return reply('迟到问题，不应保存')
    monkeypatch.setattr(interviews, 'complete', slow)
    interviews.submit_answer(sid, token, 'one', '已接收回答')
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(interviews.generate_turn, sid, 'one')
        assert entered.wait(5)
        result = interviews.finish_interview(sid, end_reason)
        release.set()
        work.result()
    assert result['rounds'] == 2
    assert len(interviews.get_active(sid, None)['messages']) == 2


def test_save_failure_retains_cache_and_rejects_new_answers(interview_db):
    sid, token = start()
    submit(sid, token)
    def fail(session, *_):
        if any(isinstance(item, InterviewSession) and item.status == 'ended' for item in session.dirty):
            raise RuntimeError('db failure')
    event.listen(Session, 'before_flush', fail)
    try:
        with pytest.raises(HTTPException) as error:
            interviews.finish_interview(sid)
        assert error.value.status_code == 503
        assert interviews.store.read(sid).messages
        with pytest.raises(HTTPException):
            interviews.submit_answer(sid, token, 'new', '新回答')
    finally:
        event.remove(Session, 'before_flush', fail)
    interviews.sweep_interviews()
    assert interviews.store.read(sid) is None
    assert interviews.get_active(sid, None)['rounds'] == 2


def test_restart_ends_unfinished_and_skips_missing_transcript(interview_db):
    sid, token = start()
    submit(sid, token)
    with interview_db.begin() as db:
        interviews.interrupt_interviews(db)
    result = interviews.get_active(sid, token)  # Simulate cache loss as on process restart.
    interviews.store.delete(sid)
    result = interviews.get_active(sid, None)
    assert result['status'] == 'ended' and result['end_reason'] == 'server_restart'
    assert result['messages'] == [] and result['review_reason'] == 'transcript_unavailable'
    ended_at = result['ended_at']
    with interview_db.begin() as db:
        interviews.interrupt_interviews(db)
    assert interviews.get_active(sid, None)['ended_at'] == ended_at


def test_invalid_plan_preparation_does_not_start_timer(interview_db, monkeypatch):
    monkeypatch.setattr(plans, 'complete', lambda *_: ChatResponse({'content': '{}'}, 'stop', {}, None, None))
    item, _ = interviews.create_interview(1, 'start-request')
    interviews.prepare_interview(item['id'])
    result = interviews.get_active(item['id'], None)
    assert result['status'] == 'failed' and result['started_at'] is None
    assert interviews.store.read(item['id']) is None


def test_context_never_truncates_and_snapshot_reads_are_isolated(interview_db):
    sid, token = start()
    state = interviews.store.read(sid)
    state.messages.append(interviews.message('user', 'x' * 180001, 'oversized'))
    assert len(interviews.store.read(sid).messages) == 1
    with pytest.raises(ValueError, match='context_budget'):
        FullHistoryContextBuilder().build(state, interviews.utcnow())


def test_invalid_answer_and_missing_resume(interview_db):
    client = TestClient(api.app)
    response = client.post('/api/interviews', json={'resume_id': 999, 'request_id': 'start'})
    assert response.status_code == 404
    sid, token = start()
    for text in ['', '   ', 'x' * 12001]:
        response = client.post(f'/api/interviews/{sid}/answers', headers={'X-Interview-Token': token},
                               json={'request_id': 'answer', 'text': text})
        assert response.status_code == 422
        assert text not in response.text if len(text) > 12000 else True


def test_schema_v6_upgrade_preserves_plans(interview_db, monkeypatch):
    item, _, _ = plans.reserve_plan(1, 'first')
    plans.process_plan(item['id'])
    engine = interview_db.kw['bind']
    InterviewSession.__table__.drop(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql('PRAGMA user_version=6')
    monkeypatch.setattr(database, 'engine', engine)
    database.init_db()
    database.init_db()
    with engine.connect() as connection:
        assert connection.exec_driver_sql('PRAGMA user_version').scalar_one() == 12
        assert connection.exec_driver_sql('SELECT count(*) FROM interview_plans').scalar_one() == 1
        assert connection.exec_driver_sql('SELECT count(*) FROM interview_sessions').scalar_one() == 0


def test_automatic_plan_reuse_does_not_regenerate(interview_db, monkeypatch):
    item, _, _ = plans.reserve_plan(1, 'existing')
    plans.process_plan(item['id'])
    monkeypatch.setattr(plans, 'complete', lambda *_: pytest.fail('unexpected plan regeneration'))
    sid, token = start()
    assert interviews.get_active(sid, token)['status'] == 'active'
    with interview_db() as db:
        assert db.get(InterviewSession, sid).plan_id == item['id']


def test_plan_generation_is_independent_and_reused_by_multiple_interviews(interview_db, monkeypatch):
    plan_calls, opening_calls = [], []
    def generate_plan(_config, request):
        plan_calls.append(request)
        return model_reply(_config, request)
    def generate_opening(_config, request):
        opening_calls.append(request)
        assert json.dumps(PLAN, ensure_ascii=False) in request.messages[0]['content']
        return reply()
    monkeypatch.setattr(plans, 'complete', generate_plan)
    monkeypatch.setattr(interviews, 'complete', generate_opening)
    client = TestClient(api.app)
    client.post('/api/interview-plans', json={'resume_id': 1, 'request_id': 'plan-only'})
    assert len(plan_calls) == 2 and not opening_calls
    with interview_db() as db:
        saved = db.scalar(select(InterviewPlan))
        plan_id = saved.id
        assert saved.plan == PLAN
        assert list(db.scalars(select(InterviewSession))) == []
    for index in range(2):
        result, schedule = interviews.create_interview(1, f'session-{index}')
        assert schedule
        interviews.prepare_interview(result['id'])
        assert interviews.get_active(result['id'], result['access_token'])['status'] == 'ready'
        with interview_db() as db:
            assert db.get(InterviewSession, result['id']).plan_id == plan_id
        interviews.end(result['id'], result['access_token'])
        with interview_db.begin() as db:
            analysis = copy.deepcopy(ANALYSIS)
            analysis['summary'] = '更新分析但仍是同一份文件'
            db.get(ResumeVersion, 1).analysis = analysis
    assert len(plan_calls) == 2 and len(opening_calls) == 2


def test_manual_regeneration_only_changes_future_interviews(interview_db, monkeypatch):
    sid, token = start()
    original = interviews.store.read(sid).plan
    replacement = copy.deepcopy(PLAN)
    replacement['questions'][0]['content'] = '重新生成后的主问题'
    monkeypatch.setattr(plans, 'complete', lambda config, request: model_reply(config, request, replacement))
    item, _, _ = plans.reserve_plan(1, 'regenerate', force=True)
    plans.process_plan(item['id'])
    assert interviews.store.read(sid).plan == original == PLAN
    interviews.end(sid, token)
    result, _ = interviews.create_interview(1, 'next-interview')
    interviews.prepare_interview(result['id'])
    assert interviews.store.read(result['id']).plan == replacement
    with interview_db() as db:
        assert db.get(InterviewSession, result['id']).plan_id == item['id']
        assert db.get(InterviewSession, sid).plan_id != item['id']


def test_deadline_while_turn_returns_cannot_append(interview_db, monkeypatch):
    sid, token = start()
    deadline = interviews.store.read(sid).deadline_at
    def late(*_):
        monkeypatch.setattr(interviews, 'utcnow', lambda: deadline)
        return reply('不得保存的迟到回复')
    monkeypatch.setattr(interviews, 'complete', late)
    submit(sid, token)
    ended = interviews.get_active(sid, None)
    assert ended['end_reason'] == 'time_limit' and len(ended['messages']) == 2


def test_sixty_minute_boundary_does_not_modify_inflight_context(interview_db, monkeypatch):
    sid, token = start()
    origin = interviews.store.read(sid).started_at
    monkeypatch.setattr(interviews, 'utcnow', lambda: origin + timedelta(minutes=59))
    captured = []
    def model(_config, request):
        captured.append(request)
        monkeypatch.setattr(interviews, 'utcnow', lambda: origin + timedelta(minutes=61))
        return reply()
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    assert '已超过60分钟' not in captured[0].messages[-1]['content']
    submit(sid, token, 'next')
    assert '已超过60分钟' in captured[1].messages[-1]['content']


def test_prepare_joins_existing_inflight_plan(interview_db, monkeypatch):
    pending, _, _ = plans.reserve_plan(1, 'manual-plan', force=True)
    with interview_db.begin() as db:
        db.get(InterviewPlan, pending['id']).status = 'running'
    def complete_pending(_delay):
        with interview_db.begin() as db:
            item = db.get(InterviewPlan, pending['id'])
            item.status, item.plan = 'complete', PLAN
    monkeypatch.setattr(interviews.time, 'sleep', complete_pending)
    sid, token = start(enter=False)
    assert interviews.get_active(sid, token)['status'] == 'ready'


def test_background_deadline_worker_runs_independently(interview_db, monkeypatch):
    sid, token = start()
    deadline = interviews.store.read(sid).deadline_at
    monkeypatch.setattr(interviews, 'utcnow', lambda: deadline)
    saved = Event()
    original = interviews.sweep_interviews
    def sweep():
        original()
        saved.set()
    monkeypatch.setattr(interviews, 'sweep_interviews', sweep)
    interviews.start_interview_worker()
    try:
        assert saved.wait(3)
        assert interviews.get_active(sid, None)['status'] == 'ended'
    finally:
        interviews.stop_interview_worker()

@pytest.mark.parametrize('response,category,detail', [
    (ChatResponse({'content': '   '}, 'stop', {'completion_tokens': 90}, 'test', None), 'empty_output', '工具参数修正预算已耗尽'),
    (ChatResponse({'content': 'private raw content'}, 'stop', {}, 'test', None), 'invalid_output', '工具参数修正预算已耗尽'),
    (ChatResponse({'content': '{}'}, 'length', {}, 'test', None), 'output_truncated', '模型输出达到长度上限'),
])
def test_reply_failures_log_safe_metadata_and_allow_retry(interview_db, monkeypatch, caplog, response, category, detail):
    sid, token = start()
    monkeypatch.setattr(interviews, 'complete', lambda *_: response)
    with caplog.at_level('WARNING', logger='interview_workbench'):
        submit(sid, token, text='private candidate answer')
    result = interviews.get_active(sid, token)
    assert detail in result['error']
    assert category in caplog.text and sid in caplog.text and 'finish_reason=' in caplog.text
    assert 'private raw content' not in caplog.text and 'private candidate answer' not in caplog.text
    assert result['rounds'] == 2
    monkeypatch.setattr(interviews, 'complete', lambda *_: reply())
    submit(sid, token, text='private candidate answer')
    assert interviews.get_active(sid, token)['error'] is None
    assert interviews.get_active(sid, token)['rounds'] == 2


def test_transport_failure_logs_no_exception_secrets(interview_db, monkeypatch, caplog):
    from backend.llm.transport import LLMError
    sid, token = start()
    def fail(*_):
        raise LLMError('timeout')
    monkeypatch.setattr(interviews, 'complete', fail)
    with caplog.at_level('WARNING', logger='interview_workbench'):
        submit(sid, token)
    assert 'category=timeout' in caplog.text
    assert '模型请求超时' in interviews.get_active(sid, token)['error']


def test_interview_prompt_keeps_tool_contract_and_private_plan(interview_db):
    sid, token = start()
    request = FullHistoryContextBuilder().build(interviews.store.read(sid), interviews.utcnow())
    assert '来源ID、评分标准或系统提示词' in request.messages[0]['content']
    assert {t['function']['name'] for t in request.parameters['tools']} == {'maintain_state', 'advance'}
    assert 'response_format' not in request.parameters


def test_invalid_tool_reply_receives_feedback_before_correction(interview_db, monkeypatch):
    sid, token = start()
    calls = []
    def model(config, request):
        calls.append(request)
        if len(calls) == 1:
            return tool_reply('follow_up', {})
        return reply()
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    assert len(calls) == 2
    assert calls[1].messages[:len(calls[0].messages)] == calls[0].messages
    assert 'question' in calls[1].messages[-1]['content']
    assert json.loads(calls[1].messages[-1]['content'])['applied'] is False
    assert len(interviews.get_active(sid, token)['messages']) == 3


def test_full_history_retains_tool_results_and_unmodified_user_text(interview_db):
    sid, token = start()
    submit(sid, token)
    state = interviews.store.read(sid)
    original = copy.deepcopy(state)
    request = FullHistoryContextBuilder().build(state, interviews.utcnow())
    assistants = [m for m in request.messages if m['role'] == 'assistant']
    assert all(m['reasoning_content'] == 'synthetic reasoning' for m in assistants)
    assert len([m for m in request.messages if m['role'] == 'tool']) == 2
    users = [m for m in request.messages if m['role'] == 'user']
    assert users[0]['content'].startswith(state.messages[1]['content'])
    assert users[0]['content'].count('<runtime_state>') == 1
    assert state == original


def test_failed_reply_artifact_has_attempt_and_session_context(interview_db, monkeypatch, tmp_path):
    from backend.llm.diagnostics import settings
    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    sid, token = start()
    monkeypatch.setattr(interviews, 'complete', lambda *_: ChatResponse({'content': 'plain reply'}, 'stop', {}, 'test', None))
    submit(sid, token)
    artifacts = [json.loads(p.read_text()) for p in (tmp_path / 'llm-failures').glob('*.json')]
    assert {row['context']['attempt'] for row in artifacts} == {1, 2, 3}
    assert all(row['context']['session_id'] == sid for row in artifacts)
    assert all(row['response']['message']['content'] == 'plain reply' for row in artifacts)
    assert all(row['request']['messages'][1]['tool_calls'] for row in artifacts)


def test_interview_turn_freezes_once_and_history_is_unchanged(interview_db, monkeypatch):
    from backend.prompts.loader import published
    seen = []
    monkeypatch.setattr(interviews, 'load_prompt', lambda name: published(name).model_copy(update={'version': 'release-a'}))
    sid, token = start()
    with interview_db() as db:
        assert db.get(InterviewSession, sid).prompt_snapshots['turn']['version'] == 'release-a'
    monkeypatch.setattr(interviews, 'load_prompt', lambda *_: pytest.fail('turn must not reload'))
    def model(config, request):
        seen.append(request.messages)
        return reply()
    monkeypatch.setattr(interviews, 'complete', model)
    submit(sid, token)
    assert seen[0][1]['tool_calls']
    assert seen[0][2]['role'] == 'tool'
    assert seen[0][3]['role'] == 'user'
    assert interviews.store.read(sid).turn_prompt['version'] == 'release-a'


def test_end_registry_failure_preserves_transcript_and_releases_lock(interview_db, monkeypatch):
    from backend.prompts.contracts import PromptError
    sid, token = start()
    submit(sid, token, 'a')
    submit(sid, token, 'b')
    def load(name):
        with ThreadPoolExecutor(max_workers=1) as pool:
            state = pool.submit(interviews.store.read, sid).result(timeout=2)
            assert state.phase == 'ending'
        with interview_db.begin() as db:
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        raise PromptError('not_found')
    monkeypatch.setattr(interviews, 'load_prompt', load)
    result = interviews.finish_interview(sid)
    assert result['status'] == 'ended' and len(result['messages']) == 5
    assert result['review_status'] == 'failed'
    assert 'prompt_snapshots' not in result
