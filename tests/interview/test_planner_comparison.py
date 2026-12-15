"""同输入 A/B/C 离线协议对照。模拟输出仅用于检查信息流和调用开销。"""

import copy
import json

import pytest

from backend.interview import planner_agent, planning_sources, plans
from backend.models import InterviewPlan
from scripts.planner_baseline import audit
from tests.interview.test_interview_plans import (
    CRITERIA, QUESTIONS, plan_db, reply, reserve,
)
from tests.interview.test_planner_agent import simulate


@pytest.mark.parametrize('scenario', ['cold', 'weakness', 'improved'])
def test_fixed_planner_comparison(plan_db, monkeypatch, scenario):
    knowledge = [{'id': 'cache', 'domain': 'Redis', 'name': '缓存更新',
                  'summary': '更新时机', 'content': '缓存失效后读取数据源。'}]
    observations = [] if scenario == 'cold' else [{
        'name': '缓存更新', 'summary': '历史判断' + scenario,
        'weaknesses' if scenario == 'weakness' else 'strengths': [
            {'summary': '异常恢复', 'source_message_ids': ['private-id']}],
    }]
    monkeypatch.setattr(planning_sources.knowledge, 'planning_library', lambda: knowledge)
    monkeypatch.setattr(planning_sources.profile, 'snapshot', lambda db: observations)
    script = [('list_materials', {'kind': 'knowledge', 'keyword': 'Redis'}),
              ('read_materials', {'refs': ['k1'] + (['p1'] if observations else [])}),
              ('submit_selection', {'knowledge_refs': ['k1'], 'guidance': '考察缓存更新'})]
    calls = simulate(monkeypatch, *script)
    original = planner_agent.select_materials
    snapshots = []
    for variant in 'ABC':
        monkeypatch.setattr(plans.settings, 'planner_agent_enabled', variant != 'A')
        captured = []

        def preselect(config, resume, rows, profile):
            # B 直接给定同一候选材料及摘要，跳过自主工具循环。
            return {'knowledge': rows, 'guidance': json.dumps(profile, ensure_ascii=False),
                    'metrics': {'calls': 0, 'total_tokens': 0}}

        def generate(config, request):
            payload = json.loads(request.messages[1]['content'])
            captured.append(payload)
            if request.prompt_refs[0]['name'].endswith('criteria'):
                return reply(CRITERIA)
            design = copy.deepcopy(QUESTIONS)
            if variant != 'A':
                for q in design['questions']:
                    q['knowledge_refs'] = ['K1']
            return reply(design)

        monkeypatch.setattr(planner_agent, 'select_materials', preselect if variant == 'B' else original)
        monkeypatch.setattr(plans, 'complete', generate)
        item, _, _ = reserve(variant, force=True)
        plans.process_plan(item['id'])
        with plan_db() as db:
            plan = db.get(InterviewPlan, item['id'])
            assert plan.status == 'complete'
            snapshots.append(plan.source_snapshot)
            report = audit(plans.settings.data_dir / 'plans.db')
        assert len(captured) == 2 and len(calls) == (3 if variant == 'C' else 0)
        assert report['plans'][-1]['model_calls'] == (5 if variant == 'C' else 2)
        assert ('materials' in captured[0]) == (variant != 'A')
        assert '历史判断' not in str(captured[1]) and 'private-id' not in str(captured)
        assert 'guidance' not in captured[1]
    assert snapshots[1] == snapshots[2]
    assert snapshots[0] == {k: v for k, v in snapshots[1].items() if k != 'planning'}
