import copy
import json

import pytest

from backend.interview import plans, planning_sources, planner_agent
from backend.models import InterviewPlan
from tests.interview.test_interview_plans import CRITERIA, QUESTIONS, plan_db, reply, reserve


@pytest.fixture
def personalized(plan_db, monkeypatch):
    monkeypatch.setattr(plans.settings, 'planner_agent_enabled', True)
    rows = [{'id': 'private-key', 'domain': 'MySQL', 'name': 'MVCC',
             'summary': '事务可见性', 'content': '固定技术材料'}]
    observations = [{'name': '事务', 'summary': '历史判断', 'weaknesses': [
        {'summary': '表现待提升', 'source_message_ids': ['private-message']}]}]
    monkeypatch.setattr(planning_sources.knowledge, 'planning_library', lambda: rows)
    monkeypatch.setattr(planning_sources.profile, 'snapshot', lambda db: observations)
    return rows, observations


def test_materials_frozen_and_isolated_on_retry(plan_db, personalized, monkeypatch):
    rows, observations = personalized
    calls = []

    def select(config, resume, knowledge, profile):
        calls.append('select')
        assert knowledge[0]['content'] == '固定技术材料'
        assert profile[0]['summary'] == '历史判断'
        assert 'private-message' not in str(profile)
        return {'guidance': '内部选材意图', 'knowledge': knowledge}

    def generate(config, request):
        stage = request.prompt_refs[0]['name'].split('-')[-1]
        calls.append(stage)
        payload = json.loads(request.messages[1]['content'])
        assert '历史判断' not in str(payload) and 'private-key' not in str(payload)
        assert payload['materials'][0]['excerpt'] == '固定技术材料'
        if stage == 'questions':
            assert payload['guidance'] == '内部选材意图'
            value = copy.deepcopy(QUESTIONS)
            for index, question in enumerate(value['questions']):
                question['knowledge_refs'] = ['K1'] if index == 0 else []
            return reply(value)
        assert 'guidance' not in payload
        return reply(CRITERIA if calls.count('criteria') > 2 else {})

    monkeypatch.setattr(planner_agent, 'select_materials', select)
    monkeypatch.setattr(plans, 'complete', generate)
    item, _, _ = reserve()
    pid = item['id']
    rows[0]['content'] = '新版资料'
    observations[0]['summary'] = '新观察'
    plans.process_plan(pid)
    assert plans.reserve_retry(pid, 'retry')[1]
    plans.process_plan(pid)
    assert calls == ['select', 'questions', 'criteria', 'criteria', 'criteria']
    with plan_db() as db:
        saved = db.get(InterviewPlan, pid)
        assert saved.status == 'complete'
        assert saved.plan['questions'][0]['knowledge_ids'] == ['private-key']
        assert '历史判断' not in str(saved.plan)
    assert reserve('first')[0]['id'] == pid
    assert reserve('new')[0]['id'] != pid


def test_bad_selection_cannot_be_replaced_by_silent_fallback(plan_db, personalized, monkeypatch):
    def fail(*args):
        raise ValueError('planner_round_budget')

    monkeypatch.setattr(planner_agent, 'select_materials', fail)
    item, _, _ = reserve()
    plans.process_plan(item['id'])
    with plan_db() as db:
        saved = db.get(InterviewPlan, item['id'])
        assert saved.status == 'failed' and saved.plan is None
        assert saved.steps['selection']['status'] == 'failed'
        assert not saved.steps['questions']['attempts']


def test_frozen_library_corruption_stops_before_model(plan_db, personalized, monkeypatch):
    item, _, _ = reserve()
    cache, = (plans.settings.data_dir / 'planning-sources').glob('*.gz')
    cache.write_bytes(b'corrupted')
    monkeypatch.setattr(planner_agent, 'complete', lambda *_: pytest.fail('unexpected call'))
    plans.process_plan(item['id'])
    with plan_db() as db:
        assert db.get(InterviewPlan, item['id']).status == 'failed'


def test_selection_to_questions_with_real_tool_protocol(plan_db, personalized, monkeypatch):
    from tests.interview.test_planner_agent import simulate, SUBMIT

    monkeypatch.setattr(plans.settings, 'interview_plan_output_mode', 'json_schema')
    calls = simulate(monkeypatch, ('list_materials', {'kind': 'knowledge'}),
                     ('read_materials', {'refs': ['k1', 'p1']}), SUBMIT)
    attempts = []

    def generate(config, request):
        if request.prompt_refs[0]['name'].endswith('criteria'):
            return reply(CRITERIA)
        assert 'knowledge_refs' in str(request.parameters['response_format'])
        value = copy.deepcopy(QUESTIONS)
        for q in value['questions']:
            q['knowledge_refs'] = ['K1' if attempts else 'K2']
        attempts.append(1)
        return reply(value)

    monkeypatch.setattr(plans, 'complete', generate)
    item, _, _ = reserve()
    plans.process_plan(item['id'])
    with plan_db() as db:
        record = db.get(InterviewPlan, item['id'])
        assert record.status == 'complete'
        assert record.source_hash == plans.digest(record.source_snapshot)
        assert len(calls) == 3 and len(attempts) == 2
        assert record.steps['selection']['result']['metrics']['total_tokens'] == 24
    assert reserve('same-materials')[0]['id'] == item['id']
    personalized[1][0]['summary'] = '新证据'
    assert plans.plan_status(1)['available'] is None
