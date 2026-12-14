"""验证计划生成、重复请求和失败重试。"""

import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend import api, db as database
from backend.interview import plans as plans
from backend import resumes
from backend.llm.transport import ChatResponse, LLMConfig, LLMError
from backend.models import InterviewPlan, InterviewPlanRequest, ResumeVersion
from backend.db import Base


CONTENT = '负责订单服务架构设计，使用Redis缓存和Kafka消息队列，将接口延迟降低30%。'
ANALYSIS = {
    'summary': '需要核实个人贡献和测量口径。',
    'points': [{'title': '性能优化', 'evidence': '将接口延迟降低30%', 'reason': '核实优化方法。',
                'priority': 'high', 'directions': ['如何测量延迟？']}],
    'optimization': {'summary': '补充指标口径。', 'improvements': [
        {'title': '补充测量方法', 'issue': '口径不清', 'suggestion': '说明负载', 'example': '负载为【待补充】'},
    ]},
}
PLAN = {'dimensions': [{'dimension': '工程实践', 'scoring_criteria': '0–3概念错误，4–6部分正确，7–8完整，9–10深入且可验证。'}],
        'questions': [{'content': f'问题{i}：请解释优化措施与个人贡献。', 'dimension': '工程实践',
                       'source_point_refs': ['point_1']} for i in range(4)]}


QUESTIONS = {'dimensions': [{'dimension': row['dimension']} for row in PLAN['dimensions']],
             'questions': [{key: row[key] for key in ('content', 'dimension')} | {'source_titles': ['性能优化']}
                           for row in PLAN['questions']]}
CRITERIA = {'dimensions': copy.deepcopy(PLAN['dimensions'])}


def model_reply(_config, request, plan=None):
    value = plan or PLAN
    if request.prompt_refs[0]['name'] == 'resume-agent-criteria':
        return reply({'dimensions': [{'dimension': row['dimension'], 'scoring_criteria': row['scoring_criteria']}
                                     for index, row in enumerate(value['dimensions'])]})
    return reply({'dimensions': [{'dimension': row['dimension']} for row in value['dimensions']],
                  'questions': [{key: row[key] for key in ('content', 'dimension')} | {'source_titles': ['性能优化']}
                                for row in value['questions']]})

@pytest.fixture
def plan_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'plans.db'}", connect_args={'check_same_thread': False})
    event.listen(engine, 'connect', database.sqlite_pragmas)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(plans, 'SessionLocal', sessions)
    monkeypatch.setattr(api, 'SessionLocal', sessions)
    monkeypatch.setattr(resumes, 'SessionLocal', sessions)
    monkeypatch.setattr(plans, 'complete', model_reply)
    monkeypatch.setattr(plans, 'configured_llm', lambda: LLMConfig(
        'https://model.example/v1', 'private-key', 'configured-model'))
    with sessions.begin() as db:
        db.add(ResumeVersion(id=1, filename='test.md', content=CONTENT, content_hash='hash',
                             status='complete', analysis=copy.deepcopy(ANALYSIS), analysis_schema_version=2))
    yield sessions
    engine.dispose()


def reply(data=None, **kwargs):
    return ChatResponse({'content': json.dumps(data if data is not None else PLAN)},
                        kwargs.get('finish_reason', 'stop'), {'completion_tokens': 200}, 'resolved-model', 'request-1')


def reserve(request_id='first', force=False):
    return plans.reserve_plan(1, request_id, force=force)


def test_generation_freezes_sources_metadata_and_hides_plan(plan_db, monkeypatch):
    calls = []
    def generate(config, request):
        calls.append((config, request))
        assert request.parameters['response_format'] == {'type': 'json_object'}
        source = json.loads(request.messages[1]['content'])
        if request.prompt_refs[0]['name'] == 'resume-agent-questions':
            assert source['content'] == CONTENT
        else:
            assert source['dimensions'][0] == {'dimension': '工程实践'}
            assert source['questions'][0] == {key: PLAN['questions'][0][key] for key in ('content', 'dimension')}
            assert source['evidence'] == [ANALYSIS['points'][0]['evidence']]
        assert 'optimization' not in source
        return model_reply(config, request)
    monkeypatch.setattr(plans, 'complete', generate)
    client = TestClient(api.app)
    response = client.post('/api/interview-plans', json={'resume_id': 1, 'request_id': 'first'})
    assert response.status_code == 202
    assert response.json()['plan']['status'] == 'queued'
    result = client.get('/api/interview-plans?resume_id=1').json()
    assert result['eligible'] is True
    assert result['available']['status'] == 'complete'
    assert result['latest'] == result['available']
    item_id = result['available']['id']
    assert client.get(f'/api/interview-plans/{item_id}').json() == result['available']
    assert set(result['available']) == {'id', 'resume_id', 'status', 'error', 'created_at', 'completed_at'}
    assert '问题0' not in response.text + json.dumps(result, ensure_ascii=False)
    with plan_db() as db:
        item = db.get(InterviewPlan, item_id)
        assert item.plan == PLAN
        assert item.source_snapshot['analysis_hash'] == plans.digest({key: ANALYSIS[key] for key in ('summary', 'points')})
        assert item.source_hash == plans.digest(item.source_snapshot)
        assert item.prompt_hash == plans.digest(item.prompt_snapshot)
        assert item.prompt_id == 'resume-agent-questions'
        assert item.prompt_version == item.prompt_snapshot['template']['version']
        assert item.schema_version == 1
        assert item.model == 'resolved-model'
        assert item.response_metadata['request_id'] == 'request-1'
        assert 'private-key' not in json.dumps(item.generation_config)
    assert len(calls) == 2


@pytest.mark.parametrize('mode', ['json_object', 'json_schema'])
def test_foundation_questions_without_project_references_survive_generation_and_reuse(plan_db, monkeypatch, mode):
    monkeypatch.setattr(plans.settings, 'interview_plan_output_mode', mode)
    questions = copy.deepcopy(QUESTIONS)
    questions['dimensions'].append({'dimension': '并发原子性'})
    questions['questions'][0] = {
        'content': '多个线程对一个volatile整数执行自增，最终结果有哪些可能？',
        'dimension': '并发原子性', 'source_titles': [],
    }
    criteria = copy.deepcopy(CRITERIA)
    criteria['dimensions'].append({'dimension': '并发原子性', 'scoring_criteria': '按机制理解和场景推理评价。'})
    def generate(config, request):
        if request.prompt_refs[0]['name'] == 'resume-agent-questions':
            return reply(questions)
        payload = json.loads(request.messages[1]['content'])
        assert payload['questions'][0]['dimension'] == '并发原子性'
        assert payload['evidence'] == [ANALYSIS['points'][0]['evidence']]
        return reply(criteria)
    monkeypatch.setattr(plans, 'complete', generate)
    item, _, _ = reserve()
    plans.process_plan(item['id'])
    with plan_db() as db:
        record = db.get(InterviewPlan, item['id'])
        assert record.status == 'complete'
        assert record.plan['questions'][0]['source_point_refs'] == []
        assert record.plan['questions'][1]['source_point_refs'] == ['point_1']
        assert plans.validate_plan(record.plan, record.source_snapshot) == record.plan
    reused, flag, schedule = reserve('reuse-foundation')
    assert reused['id'] == item['id'] and flag and not schedule


@pytest.mark.parametrize('change', ['missing_points', 'bad_evidence', 'branch_error', 'blank_direction', 'bad_type'])
def test_requires_valid_deep_dive(plan_db, change):
    with plan_db.begin() as db:
        resume = db.get(ResumeVersion, 1)
        data = copy.deepcopy(ANALYSIS)
        if change == 'missing_points':
            data['points'] = []
        elif change == 'bad_evidence':
            data['points'][0]['evidence'] = '不存在的原文依据'
        elif change == 'branch_error':
            data['deep_dive_error'] = 'failed'
        elif change == 'blank_direction':
            data['points'][0]['directions'] = ['  ']
        else:
            data['points'][0]['title'] = 42
        resume.analysis = data
    client = TestClient(api.app)
    assert client.post('/api/interview-plans', json={'resume_id': 1, 'request_id': 'first'}).status_code == 409
    assert client.get('/api/interview-plans?resume_id=1').json()['eligible'] is False
    with plan_db() as db:
        assert list(db.scalars(select(InterviewPlan))) == []


@pytest.mark.parametrize('invalid', ['short', 'long', 'blank_question', 'blank_dimension',
                                      'duplicate_refs', 'unknown_refs', 'unknown_dimension', 'duplicate_dimensions',
                                      'model_generated_id', 'wrong_type', 'not_object'])
def test_invalid_output_fails_after_one_bounded_regeneration(plan_db, monkeypatch, invalid):
    data = copy.deepcopy(QUESTIONS)
    if invalid == 'short':
        data['questions'] = data['questions'][:3]
    elif invalid == 'long':
        data['questions'] *= 3
    elif invalid == 'blank_question':
        data['questions'][0]['content'] = '  '
    elif invalid == 'blank_dimension':
        data['questions'][0]['dimension'] = ''
    elif invalid == 'duplicate_refs':
        data['questions'][0]['source_titles'] *= 2
    elif invalid == 'unknown_refs':
        data['questions'][0]['source_titles'] = ['不存在的深挖点']
    elif invalid == 'unknown_dimension':
        data['questions'][0]['dimension'] = '未知'
    elif invalid == 'duplicate_dimensions':
        data['dimensions'] *= 2
    elif invalid == 'model_generated_id':
        data['dimensions'][0]['dimension_id'] = 'invented'
    elif invalid == 'wrong_type':
        data['questions'][0]['content'] = 123
    else:
        data = []
    calls = []
    monkeypatch.setattr(plans, 'complete', lambda *_: calls.append(1) or reply(data))
    item, _, schedule = reserve()
    assert schedule
    plans.process_plan(item['id'])
    with plan_db() as db:
        result = db.get(InterviewPlan, item['id'])
        assert result.status == 'failed'
        assert result.plan is None and result.completed_at
        assert '校验失败' in result.error
    assert len(calls) == 2
    assert plans.plan_status(1)['available'] is None


def test_reuse_latest_valid_plan_and_manual_generation_keeps_history(plan_db):
    first, _, _ = reserve()
    plans.process_plan(first['id'])
    reused, flag, schedule = reserve('automatic-start')
    assert flag and not schedule and reused['id'] == first['id']
    newer, flag, schedule = reserve('manual', force=True)
    assert not flag and schedule and newer['id'] != first['id']
    plans.process_plan(newer['id'])
    assert reserve('next-start')[0]['id'] == newer['id']
    with plan_db() as db:
        assert len(list(db.scalars(select(InterviewPlan)))) == 2


def test_concurrent_requests_and_replays_cannot_duplicate_generation(plan_db, monkeypatch):
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda request_id: reserve(request_id, force=True), ['a', 'a', 'b', 'c']))
    assert len({item[0]['id'] for item in results}) == 1
    assert sum(item[2] for item in results) == 1
    calls = []
    monkeypatch.setattr(plans, 'complete', lambda *args: calls.append(1) or model_reply(*args))
    plan_id = results[0][0]['id']
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(plans.process_plan, [plan_id] * 3))
    assert calls == [1, 1]
    # Requests that joined an in-flight task remain bound to it after completion.
    for request_id in ['a', 'b', 'c']:
        item, reused, schedule = reserve(request_id, force=True)
        assert item['id'] == plan_id and reused and not schedule
    with plan_db() as db:
        assert len(list(db.scalars(select(InterviewPlanRequest)))) == 3


def test_analysis_changes_reuse_plan_until_explicit_regeneration(plan_db):
    first, _, _ = reserve()
    plans.process_plan(first['id'])
    with plan_db.begin() as db:
        original = copy.deepcopy(db.get(InterviewPlan, first['id']).source_snapshot)
        resume = db.get(ResumeVersion, 1)
        data = copy.deepcopy(ANALYSIS)
        data['points'][0]['reason'] = '新的核实方向'
        resume.analysis = data
    assert plans.plan_status(1)['available']['id'] == first['id']
    reused_plan, reused, schedule = reserve('new-analysis')
    assert reused and not schedule and reused_plan['id'] == first['id']
    second, reused, schedule = reserve('manual-new-analysis', force=True)
    assert schedule and not reused and second['id'] != first['id']
    plans.process_plan(second['id'])
    assert reserve('next-interview')[0]['id'] == second['id']
    with plan_db() as db:
        assert db.get(InterviewPlan, first['id']).source_snapshot == original
        assert db.get(InterviewPlan, second['id']).source_snapshot['analysis_hash'] == plans.digest({key: data[key] for key in ('summary', 'points')})


@pytest.mark.parametrize('failure', ['network', 'truncated', 'refused', 'empty', 'invalid_json'])
def test_model_failures_do_not_fallback_to_previous_plan(plan_db, monkeypatch, failure):
    first, _, _ = reserve()
    plans.process_plan(first['id'])
    def fail(*_):
        if failure == 'network':
            raise LLMError('timeout')
        if failure == 'truncated':
            return reply(finish_reason='length')
        if failure == 'refused':
            return ChatResponse({'content': None, 'refusal': 'private data'}, 'stop', {}, None, None)
        return ChatResponse({'content': '' if failure == 'empty' else 'private invalid json'}, 'stop', {}, None, None)
    monkeypatch.setattr(plans, 'complete', fail)
    second, _, _ = reserve('manual', force=True)
    plans.process_plan(second['id'])
    result = plans.get_plan_status(second['id'])
    assert result['status'] == 'failed'
    assert 'private' not in result['error']
    assert plans.plan_status(1)['available']['id'] == first['id']
    assert plans.plan_status(1)['latest']['id'] == second['id']
    # Retrying uses a fresh record and retains the failed generation for auditing.
    third, reused, schedule = reserve('retry', force=True)
    assert not reused and schedule and third['id'] != second['id']


def test_queued_generation_uses_frozen_configuration_and_input(plan_db, monkeypatch):
    first, _, _ = reserve()
    with plan_db.begin() as db:
        db.get(ResumeVersion, 1).analysis = {'different': 'analysis'}
    calls = []
    monkeypatch.setattr(plans, 'configured_llm', lambda: LLMConfig('https://changed.example', 'new-key', 'new-model'))
    monkeypatch.setattr(plans, 'complete', lambda config, request: calls.append((config, request)) or model_reply(config, request))
    plans.process_plan(first['id'])
    config, request = calls[0]
    assert config.endpoint == 'https://model.example/v1'
    assert config.model == 'configured-model'
    assert config.api_key == 'new-key'
    assert json.loads(request.messages[1]['content'])['points'][0]['title'] == '性能优化'
    assert plans.get_plan_status(first['id'])['status'] == 'complete'


def test_restart_interrupts_only_unfinished_plans_idempotently(plan_db):
    first, _, _ = reserve()
    plans.process_plan(first['id'])
    second, _, _ = reserve('pending', force=True)
    with plan_db.begin() as db:
        plans.interrupt_plans(db)
    timestamp = plans.get_plan_status(second['id'])['completed_at']
    with plan_db.begin() as db:
        plans.interrupt_plans(db)
    assert plans.get_plan_status(first['id'])['status'] == 'complete'
    assert plans.get_plan_status(second['id'])['status'] == 'failed'
    assert plans.get_plan_status(second['id'])['completed_at'] == timestamp
    plans.process_plan(second['id'])
    assert plans.get_plan_status(second['id'])['status'] == 'failed'


def test_save_failure_marks_failed_and_does_not_publish_plan(plan_db, monkeypatch):
    first, _, _ = reserve()
    def fail_successful_save(session, *_):
        if any(isinstance(item, InterviewPlan) and item.status == 'complete' for item in session.dirty):
            raise RuntimeError('private database details')
    event.listen(Session, 'before_flush', fail_successful_save)
    try:
        plans.process_plan(first['id'])
    finally:
        event.remove(Session, 'before_flush', fail_successful_save)
    result = plans.get_plan_status(first['id'])
    assert result['status'] == 'failed'
    assert result['error'] == '计划保存失败，请重新生成'
    assert plans.plan_status(1)['available'] is None


def test_missing_plan_prompt_reports_configuration_failure_without_reserving_task(plan_db, monkeypatch):
    from backend.prompts.contracts import PromptError
    def missing(_):
        raise PromptError('not_found')
    monkeypatch.setattr(plans, 'load_prompt', missing)
    monkeypatch.setattr(plans, 'complete', lambda *_: pytest.fail('must not call model'))
    result = TestClient(api.app).post('/api/interview-plans', json={'resume_id': 1, 'request_id': 'missing-template'})
    assert result.status_code == 503
    assert '提示词加载失败' in result.json()['detail'] and 'not_found' in result.json()['detail']
    assert '保存失败' not in result.json()['detail']
    with plan_db() as db:
        assert db.scalar(select(InterviewPlan.id)) is None


def test_reservation_save_failure_returns_safe_error_and_no_model_call(plan_db, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError('private database details')
    monkeypatch.setattr(plans, 'reserve_plan', fail)
    result = TestClient(api.app).post('/api/interview-plans', json={'resume_id': 1, 'request_id': 'request'})
    assert result.status_code == 503
    assert 'private' not in result.text


def test_missing_resume_and_local_origin_validation(plan_db):
    client = TestClient(api.app)
    assert client.get('/api/interview-plans?resume_id=999').status_code == 404
    assert client.get('/api/interview-plans/999').status_code == 404
    assert client.post('/api/interview-plans', json={'resume_id': 999, 'request_id': 'request'}).status_code == 404
    assert client.post('/api/interview-plans', json={'resume_id': 1, 'request_id': 'request'},
                       headers={'Origin': 'https://external.example'}).status_code == 403


def test_schema_v5_upgrade_preserves_resume_and_existing_records(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    ResumeVersion.__table__.create(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE old_data (value TEXT)")
        connection.exec_driver_sql("INSERT INTO old_data VALUES ('keep me')")
        connection.exec_driver_sql('PRAGMA user_version=5')
    with Session(engine) as db:
        db.add(ResumeVersion(filename='old.md', content=CONTENT, content_hash='hash', status='complete', analysis=ANALYSIS))
        db.commit()
    monkeypatch.setattr(database, 'engine', engine)
    database.init_db()
    database.init_db()
    with engine.connect() as connection:
        assert connection.exec_driver_sql('PRAGMA user_version').scalar_one() == 11
        assert connection.exec_driver_sql('SELECT value FROM old_data').scalar_one() == 'keep me'
        assert connection.exec_driver_sql('SELECT content FROM resume_versions').scalar_one() == CONTENT
        assert connection.exec_driver_sql('SELECT count(*) FROM interview_plans').scalar_one() == 0
        assert connection.exec_driver_sql('SELECT count(*) FROM interview_plan_requests').scalar_one() == 0
    engine.dispose()


def test_startup_marks_unfinished_plan_failed(plan_db, monkeypatch, tmp_path):
    pending, _, _ = reserve()
    monkeypatch.setattr(api, 'init_db', lambda: None)
    monkeypatch.setattr(api, 'load_credential', lambda: None)
    monkeypatch.setattr(api.settings, 'data_dir', tmp_path)
    with TestClient(api.app) as client:
        result = client.get(f"/api/interview-plans/{pending['id']}").json()
        assert result['status'] == 'failed' and '服务中断' in result['error']


def test_reuse_ignores_invalid_saved_plan_and_other_resume_versions(plan_db):
    first, _, _ = reserve()
    plans.process_plan(first['id'])
    with plan_db.begin() as db:
        db.get(InterviewPlan, first['id']).plan = {'questions': []}
        db.add(ResumeVersion(id=2, filename='another.md', content=CONTENT + '新版本', content_hash='other',
                             status='complete', analysis=ANALYSIS, analysis_schema_version=2))
    assert plans.plan_status(1)['available'] is None
    second, reused, schedule = reserve('replace-invalid')
    assert not reused and schedule and second['id'] != first['id']
    plans.process_plan(second['id'])
    another, reused, schedule = plans.reserve_plan(2, 'other-version')
    assert not reused and schedule and another['id'] != second['id']


def test_eight_questions_and_multiple_dimensions_are_accepted(plan_db):
    with plan_db() as db:
        snapshot, _ = plans.source_snapshot(db.get(ResumeVersion, 1))
    data = copy.deepcopy(PLAN)
    data['questions'] *= 2
    data['dimensions'].append({'dimension': '个人贡献', 'scoring_criteria': '0–10分，按贡献清晰程度评价。'})
    data['questions'][-1]['dimension'] = '个人贡献'
    assert len(plans.validate_plan(data, snapshot)['questions']) == 8


def test_plan_preloads_outside_write_transaction_and_reuse_skips_registry(plan_db, monkeypatch):
    from backend.prompts.loader import published
    def load(name):
        with plan_db.begin() as db:
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        return published(name).model_copy(update={'version': 'release-a'})
    monkeypatch.setattr(plans, 'load_prompt', load)
    result, _, _ = reserve('freeze')
    monkeypatch.setattr(plans, 'load_prompt', lambda *_: pytest.fail('replay must not load'))
    assert reserve('freeze')[0]['id'] == result['id']
    plans.process_plan(result['id'])
    assert reserve('reuse')[0]['id'] == result['id']
    with plan_db() as db:
        assert db.get(InterviewPlan, result['id']).prompt_version == 'release-a'


@pytest.mark.parametrize('status,optimization', [('running', None), ('failed', None), ('complete', {}), ('queued', None)])
def test_plan_needs_only_valid_deep_dive(plan_db, status, optimization):
    with plan_db.begin() as db:
        resume = db.get(ResumeVersion, 1)
        resume.status = status
        resume.analysis = {key: ANALYSIS[key] for key in ('summary', 'points')}
        if optimization is not None:
            resume.analysis = {**resume.analysis, 'optimization': optimization, 'optimization_error': 'failed'}
    client = TestClient(api.app)
    assert client.get('/api/resumes').json()[0]['interview_eligible'] is True
    assert client.get('/api/interview-plans?resume_id=1').json()['eligible'] is True
    item, _, _ = reserve()
    plans.process_plan(item['id'])
    assert plans.get_plan_status(item['id'])['status'] == 'complete'
    # Finishing optimization cannot alter the frozen deep-dive source hash.
    with plan_db.begin() as db:
        original_hash = db.get(InterviewPlan, item['id']).source_hash
        resume = db.get(ResumeVersion, 1)
        resume.analysis = copy.deepcopy(ANALYSIS)
        resume.status = 'complete'
        assert plans.source_snapshot(resume)[1] == original_hash


def test_criteria_failure_keeps_questions_and_retry_uses_frozen_inputs(plan_db, monkeypatch):
    calls = []
    def fail_criteria(config, request):
        calls.append(request)
        if request.prompt_refs[0]['name'] == 'resume-agent-criteria':
            return reply({'dimensions': [{'dimension': '未知维度', 'scoring_criteria': 'invalid'}]})
        return model_reply(config, request)
    monkeypatch.setattr(plans, 'complete', fail_criteria)
    item, _, _ = reserve()
    plans.process_plan(item['id'])
    assert len(calls) == 3
    with plan_db.begin() as db:
        record = db.get(InterviewPlan, item['id'])
        questions = copy.deepcopy(record.steps['questions'])
        assert record.status == 'failed' and record.plan is None
        assert questions['status'] == 'complete'
        assert record.steps['criteria']['status'] == 'failed'
        assert len(record.steps['criteria']['attempts']) == 2
        db.get(ResumeVersion, 1).analysis = {'invalid': 'changed after failure'}
    monkeypatch.setattr(plans, 'load_prompt', lambda *_: pytest.fail('retry must use frozen templates'))
    def succeed(config, request):
        calls.append(request)
        assert request.prompt_refs[0]['name'] == 'resume-agent-criteria'
        assert json.loads(request.messages[1]['content'])['questions'] == [
            {key: row[key] for key in ('content', 'dimension')} for row in questions['result']['questions']]
        return model_reply(config, request)
    monkeypatch.setattr(plans, 'complete', succeed)
    client = TestClient(api.app)
    response = client.post(f"/api/interview-plans/{item['id']}/retry", json={'request_id': 'retry-criteria'})
    assert response.status_code == 202
    assert len(calls) == 4
    assert client.post(f"/api/interview-plans/{item['id']}/retry", json={'request_id': 'retry-criteria'}).status_code == 202
    assert len(calls) == 4
    with plan_db() as db:
        record = db.get(InterviewPlan, item['id'])
        assert record.status == 'complete' and record.plan == PLAN
        assert record.steps['questions'] == questions
        assert len(record.steps['criteria']['attempts']) == 3


def test_validation_retry_provides_safe_feedback_and_keeps_source(plan_db, monkeypatch):
    calls = []
    def generate(config, request):
        calls.append(request)
        if len(calls) == 1:
            data = copy.deepcopy(QUESTIONS)
            data['questions'][0]['content'] = 123
            return reply(data)
        return model_reply(config, request)
    monkeypatch.setattr(plans, 'complete', generate)
    item, _, _ = reserve()
    plans.process_plan(item['id'])
    assert len(calls) == 3
    assert calls[0].messages[1] == calls[1].messages[1]
    feedback = calls[1].messages[-1]['content']
    assert 'questions' in feedback and 'string_type' in feedback
    assert '123' not in feedback
    with plan_db() as db:
        assert db.get(InterviewPlan, item['id']).steps['questions']['attempts'][0]['failure_kind'] == 'schema'


@pytest.mark.parametrize('failure,expected', [('truncated', 3), ('refusal', 1), ('transport', 1)])
def test_step_retry_limits_and_truncation_budget(plan_db, monkeypatch, failure, expected):
    calls = []
    def generate(config, request):
        calls.append(request)
        if len(calls) == 1:
            if failure == 'transport':
                raise LLMError('timeout')
            if failure == 'refusal':
                return ChatResponse({'refusal': 'private response'}, 'stop', {}, None, None)
            return reply(finish_reason='length')
        return model_reply(config, request)
    monkeypatch.setattr(plans, 'complete', generate)
    item, _, _ = reserve()
    plans.process_plan(item['id'])
    assert len(calls) == expected
    if failure == 'truncated':
        assert calls[1].parameters['max_tokens'] == 2 * calls[0].parameters['max_tokens']
        assert plans.get_plan_status(item['id'])['status'] == 'complete'
    else:
        assert plans.get_plan_status(item['id'])['status'] == 'failed'


def test_strict_schema_mode_is_frozen_and_references_are_still_checked(plan_db, monkeypatch):
    monkeypatch.setattr(plans.settings, 'interview_plan_output_mode', 'json_schema')
    item, _, _ = reserve()
    monkeypatch.setattr(plans.settings, 'interview_plan_output_mode', 'json_object')
    calls = []
    def generate(config, request):
        calls.append(request)
        format = request.parameters['response_format']
        assert format['type'] == 'json_schema' and format['json_schema']['strict']
        schema = format['json_schema']['schema']
        assert schema['additionalProperties'] is False
        assert set(schema['required']) == set(schema['properties'])
        return model_reply(config, request)
    monkeypatch.setattr(plans, 'complete', generate)
    plans.process_plan(item['id'])
    assert len(calls) == 2 and plans.get_plan_status(item['id'])['status'] == 'complete'


def test_restart_keeps_completed_step_and_retry_does_not_duplicate_claim(plan_db, monkeypatch):
    item, _, _ = reserve()
    from backend.interview.plan_steps import validate_questions
    with plan_db.begin() as db:
        record = db.get(InterviewPlan, item['id'])
        steps = copy.deepcopy(record.steps)
        steps['questions'].update(status='complete', result=validate_questions(QUESTIONS, record.source_snapshot))
        steps['criteria'].update(status='running', attempts=[{'attempt': 1, 'status': 'running'}])
        record.status, record.steps = 'running', steps
    with plan_db.begin() as db:
        plans.interrupt_plans(db)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: plans.reserve_retry(item['id'], 'retry-once'), range(3)))
    assert sum(result[1] for result in results) == 1
    calls = []
    monkeypatch.setattr(plans, 'complete', lambda *args: calls.append(args[1]) or model_reply(*args))
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(plans.process_plan, [item['id']] * 3))
    assert len(calls) == 1
    with plan_db() as db:
        record = db.get(InterviewPlan, item['id'])
        assert record.status == 'complete'
        assert record.steps['criteria']['attempts'][0]['error'] == 'interrupted'


def test_retry_cannot_overlap_new_generation_or_reuse_another_request_id(plan_db, monkeypatch):
    first, _, _ = reserve()
    monkeypatch.setattr(plans, 'complete', lambda *_: reply({}))
    plans.process_plan(first['id'])
    second, _, _ = reserve('second', force=True)
    client = TestClient(api.app)
    assert client.post(f"/api/interview-plans/{first['id']}/retry", json={'request_id': 'second'}).status_code == 409
    assert client.post(f"/api/interview-plans/{first['id']}/retry", json={'request_id': 'retry'}).status_code == 409
    assert client.post('/api/interview-plans/999/retry', json={'request_id': 'retry'}).status_code == 404
    assert client.post(f"/api/interview-plans/{second['id']}/retry", json={'request_id': 'retry'}).status_code == 409


def test_legacy_frozen_plan_still_executes_and_is_reused(plan_db, monkeypatch):
    item, _, _ = reserve()
    from backend.prompts.loader import published
    template = published('resume-interview-plan')
    with plan_db.begin() as db:
        record = db.get(InterviewPlan, item['id'])
        messages = template.render({'snapshot': json.dumps(record.source_snapshot, ensure_ascii=False)})
        record.steps = None
        record.prompt_snapshot = {'system': messages[0]['content'], 'user': messages[1]['content'],
                                  'template': template.model_dump(mode='json')}
    calls = []
    monkeypatch.setattr(plans, 'complete', lambda *_: calls.append(1) or reply())
    plans.process_plan(item['id'])
    assert calls == [1]
    assert reserve('reuse-legacy')[0]['id'] == item['id']


def test_step_attempts_share_trace_and_persist_span_ids(plan_db, monkeypatch):
    from backend import tracing
    from backend.llm import transport as llm
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, '_provider', provider)
    monkeypatch.setattr(plans, 'complete', llm.complete)
    monkeypatch.setattr(llm, '_complete', model_reply)
    try:
        item, _, _ = reserve()
        plans.process_plan(item['id'])
        spans = exporter.get_finished_spans()
        assert len({row.context.trace_id for row in spans}) == 1
        assert sum(row.name == 'llm.chat' for row in spans) == 2
        with plan_db() as db:
            steps = db.get(InterviewPlan, item['id']).steps
        attempts = [step['attempts'][0] for step in steps.values()]
        assert len({attempt['trace_id'] for attempt in attempts}) == 1
        assert len({attempt['span_id'] for attempt in attempts}) == 2
        for attempt in attempts:
            assert any(format(row.context.span_id, '016x') == attempt['span_id'] for row in spans)
    finally:
        provider.shutdown()


def test_v9_upgrade_preserves_existing_plan_and_adds_step_state(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'v9.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE interview_plans (id INTEGER PRIMARY KEY, plan JSON)')
        connection.exec_driver_sql("INSERT INTO interview_plans VALUES (1, '{\"preserved\":true}')")
        connection.exec_driver_sql('PRAGMA user_version=9')
    monkeypatch.setattr(database, 'engine', engine)
    database.init_db()
    database.init_db()
    with engine.connect() as connection:
        assert connection.exec_driver_sql('PRAGMA user_version').scalar_one() == 11
        row = connection.exec_driver_sql('SELECT plan, steps FROM interview_plans').one()
        assert json.loads(row[0]) == {'preserved': True} and row[1] is None
    engine.dispose()

@pytest.mark.parametrize('invalid', ['missing', 'duplicate', 'unknown', 'blank', 'changed_question'])
def test_criteria_contract_rejects_missing_duplicate_or_modified_fields(plan_db, invalid):
    from backend.interview.plan_steps import validate_questions, validate_criteria
    with plan_db() as db:
        source, _ = plans.source_snapshot(db.get(ResumeVersion, 1))
    questions = validate_questions(QUESTIONS, source)
    data = copy.deepcopy(CRITERIA)
    if invalid == 'missing':
        data['dimensions'] = []
    elif invalid == 'duplicate':
        data['dimensions'] *= 2
    elif invalid == 'unknown':
        data['dimensions'][0]['dimension'] = '不存在的维度'
    elif invalid == 'blank':
        data['dimensions'][0]['scoring_criteria'] = '  '
    else:
        data['questions'] = [{'content': 'attempt to overwrite'}]
    with pytest.raises(ValueError):
        validate_criteria(data, questions)


def test_duplicate_question_normalization_and_unused_dimensions_are_rejected(plan_db):
    from backend.interview.plan_steps import validate_questions
    with plan_db() as db:
        source, _ = plans.source_snapshot(db.get(ResumeVersion, 1))
    duplicate = copy.deepcopy(QUESTIONS)
    duplicate['questions'][1]['content'] = duplicate['questions'][0]['content'] + '？？'
    with pytest.raises(ValueError, match='duplicate_questions'):
        validate_questions(duplicate, source)
    unused = copy.deepcopy(QUESTIONS)
    unused['dimensions'].append({'dimension': '无问题覆盖'})
    with pytest.raises(ValueError, match='dimension_coverage'):
        validate_questions(unused, source)


@pytest.mark.parametrize('mode', ['json_object', 'json_schema'])
def test_plan_model_messages_and_output_schema_never_contain_internal_ids(plan_db, monkeypatch, mode):
    monkeypatch.setattr(plans.settings, 'interview_plan_output_mode', mode)
    calls = []
    def assert_no_ids(value):
        if isinstance(value, dict):
            for key, item in value.items():
                assert key not in {'id', 'resume_id', 'plan_id', 'trace_id', 'span_id',
                                   'dimension_id', 'question_id', 'source_point_refs',
                                   'content_hash', 'analysis_hash', 'analysis_schema_version'}
                assert_no_ids(item)
        elif isinstance(value, list):
            for item in value:
                assert_no_ids(item)
    def generate(config, request):
        calls.append(request)
        payload = json.loads(request.messages[1]['content'])
        assert_no_ids(payload)
        rendered = json.dumps(request.messages, ensure_ascii=False)
        for token in ('point_1', 'dimension_1', 'question_1', 'dimension_id', 'question_id', 'source_point_refs'):
            assert token not in rendered
        assert 'ID' not in request.messages[0]['content']
        if mode == 'json_schema':
            assert_no_ids(request.parameters['response_format']['json_schema']['schema'])
        response = model_reply(config, request)
        assert_no_ids(json.loads(response.content))
        return response
    monkeypatch.setattr(plans, 'complete', generate)
    item, _, _ = reserve()
    plans.process_plan(item['id'])
    assert len(calls) == 2
    with plan_db() as db:
        record = db.get(InterviewPlan, item['id'])
        assert record.status == 'complete' and record.plan == PLAN
        assert record.steps['questions']['result']['questions'][0]['question_id'] == 'question_1'
        assert record.steps['criteria']['result']['dimensions'][0]['dimension_id'] == 'dimension_1'


def test_previous_id_based_step_snapshots_still_resume_with_original_contract(plan_db, monkeypatch):
    from backend.interview import plan_steps_legacy as legacy
    from backend.prompts.loader import published
    item, _, _ = reserve()
    old_questions = {'dimensions': [{'dimension': '工程实践'}], 'questions': copy.deepcopy(PLAN['questions'])}
    with plan_db.begin() as db:
        record = db.get(InterviewPlan, item['id'])
        config = dict(record.generation_config)
        config.pop('content_references')
        record.generation_config = config
        steps = copy.deepcopy(record.steps)
        steps['questions'].update(status='complete', result=legacy.validate_questions(old_questions, record.source_snapshot))
        record.steps = steps
        prompt = copy.deepcopy(record.prompt_snapshot)
        old_template = published('resume-interview-criteria').model_dump(mode='json')
        old_template['messages'][0]['content'] = '返回JSON dimensions数组，每项dimension_id、scoring_criteria。'
        old_template.pop('content_hash')
        prompt['steps']['criteria'] = old_template
        prompt['schemas']['criteria'] = ' 返回JSON。'
        record.prompt_snapshot = prompt
    calls = []
    def generate(_config, request):
        calls.append(request)
        source = json.loads(request.messages[1]['content'])
        assert source['dimensions'][0]['dimension_id'] == 'dimension_1'
        return reply({'dimensions': [{'dimension_id': 'dimension_1', 'scoring_criteria': PLAN['dimensions'][0]['scoring_criteria']}]})
    monkeypatch.setattr(plans, 'complete', generate)
    plans.process_plan(item['id'])
    assert len(calls) == 1
    with plan_db() as db:
        assert db.get(InterviewPlan, item['id']).plan == PLAN


def test_title_references_are_mapped_to_code_ids_without_losing_duplicate_titles(plan_db):
    from backend.interview.plan_steps import validate_questions, questions_input
    with plan_db() as db:
        source, _ = plans.source_snapshot(db.get(ResumeVersion, 1))
    source['points'].append({**source['points'][0], 'id': 'point_2', 'reason': '同主题的另一处依据'})
    assert all('id' not in row for row in questions_input(source)['points'])
    result = validate_questions(QUESTIONS, source)
    assert result['questions'][0]['source_point_refs'] == ['point_1', 'point_2']
