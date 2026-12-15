import json

import pytest

from backend.interview import planner_agent as planner
from backend.llm.transport import ChatResponse, LLMConfig

CONFIG = LLMConfig('unused', 'unused')
KNOWLEDGE = [{'id': 'stable-id', 'domain': '存储', 'name': '事务', 'summary': '隔离级别',
              'content': '正文细节'}]
PROFILE = [{'name': '事务理解', 'summary': '待验证', 'weaknesses': [{'summary': '具体弱项', 'source_message_ids': ['private-id']}],
            'history': [{'summary': '旧评价'}]}]
SUBMIT = ('submit_selection', {'knowledge_refs': ['k1'], 'guidance': '围绕并发读写，询问隔离级别'})


def simulate(monkeypatch, *steps):
    requests = []

    def complete(config, request):
        name, arguments = steps[len(requests)]
        requests.append(request)
        call = {'id': str(len(requests)), 'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(arguments)}}
        message = {'tool_calls': [call] if name else [], 'reasoning_content': '思考'}
        return ChatResponse(message, 'tool_calls', {'prompt_tokens': 5, 'completion_tokens': 3,
                                                     'total_tokens': 8}, None, None)

    monkeypatch.setattr(planner, 'complete', complete)
    return requests


def test_snapshot_queries_and_isolation(monkeypatch):
    requests = simulate(monkeypatch, ('list_materials', {'kind': 'knowledge', 'keyword': '存储'}),
                        ('read_materials', {'refs': ['k1', 'p1']}), SUBMIT)
    result = planner.select_materials(CONFIG, {}, KNOWLEDGE, PROFILE)
    initial = requests[0].messages[1]['content']
    assert '存储' in initial and '待验证' in initial
    assert '隔离级别' not in initial and '具体弱项' not in initial
    assert '隔离级别' in requests[1].messages[-1]['content']
    assert requests[2].messages[-2]['reasoning_content'] == '思考'
    details = requests[2].messages[-1]['content']
    assert '具体弱项' in details and '正文细节' in details
    assert 'private-id' not in details and 'stable-id' not in details and '旧评价' not in details
    assert result['knowledge'] == KNOWLEDGE and '具体弱项' not in str(result)
    assert result['metrics']['calls'] == 3 and result['metrics']['total_tokens'] == 24
    assert result['metrics']['elapsed_ms'] >= 0


def test_invalid_batch_is_atomic_and_errors_recover(monkeypatch):
    requests = simulate(monkeypatch, ('read_materials', {'refs': ['k1', 'bad']}), SUBMIT,
                        ('read_materials', {'refs': ['k1'], 'url': 'unused'}),
                        ('read_materials', {'refs': ['k1', 'p1']}),
                        ('submit_selection', {'knowledge_refs': ['p1'], 'guidance': '重试'}), SUBMIT)
    assert planner.select_materials(CONFIG, {}, KNOWLEDGE, PROFILE)['knowledge'] == KNOWLEDGE
    assert [json.loads(req.messages[-1]['content'])['ok'] for req in requests[1:]] == [
        False, False, False, True, False]


def test_skip_and_budgets(monkeypatch):
    requests = simulate(monkeypatch, *[(None, {})] * planner.MAX_CALLS)
    assert planner.select_materials(CONFIG, {}, [], [])['metrics']['calls'] == 0
    with pytest.raises(ValueError, match='planner_context_budget'):
        planner.select_materials(CONFIG, {'content': 'x' * planner.MAX_CONTEXT_CHARS}, [], PROFILE)
    assert not requests
    with pytest.raises(ValueError, match='planner_round_budget'):
        planner.select_materials(CONFIG, {}, [], PROFILE)
    assert len(requests) == planner.MAX_CALLS
    assert [t['function']['name'] for t in requests[-1].parameters['tools']] == ['submit_selection']


def test_missing_usage_is_unknown_even_if_later_reported(monkeypatch):
    simulate(monkeypatch, ('read_materials', {'refs': ['k1']}), SUBMIT)
    complete = planner.complete

    def missing_usage(config, request):
        response = complete(config, request)
        if len(request.messages) == 2:
            del response.usage['total_tokens']
        return response

    monkeypatch.setattr(planner, 'complete', missing_usage)
    metrics = planner.select_materials(CONFIG, {}, KNOWLEDGE, [])['metrics']
    assert metrics['total_tokens'] is None
    assert metrics['prompt_tokens'] == 10


def test_registry_controls_declaration_execution_and_final_round(monkeypatch):
    from pydantic import TypeAdapter
    from backend.llm.tools import Tool, ToolRegistry

    executed = []

    def inspect_catalog(args, materials):
        executed.append(args.kind)
        return {'count': len(materials.catalog[args.kind])}

    tool = Tool('inspect_catalog', '统计目录', TypeAdapter(planner.Search), inspect_catalog)
    monkeypatch.setattr(planner, 'TOOLS', ToolRegistry(*planner.TOOLS, tool))
    monkeypatch.setattr(planner, 'MAX_CALLS', 2)
    inspect = (tool.name, {'kind': 'knowledge'})
    requests = simulate(monkeypatch, inspect, inspect)
    with pytest.raises(ValueError, match='planner_round_budget'):
        planner.select_materials(CONFIG, {}, KNOWLEDGE, [])
    assert requests[0].parameters['tools'][-1] == tool.definition()
    assert requests[1].parameters['tools'] == [planner.SUBMIT.definition()]
    assert json.loads(requests[1].messages[-1]['content'])['result'] == {'count': 1}
    assert executed == ['knowledge']


@pytest.mark.parametrize('fault', ['duplicate', 'batch', 'invalid_type', 'unknown_tool'])
def test_rejected_calls_do_not_grant_read_access(monkeypatch, fault):
    read = ('read_materials', {'refs': ['k1']})
    requests = simulate(monkeypatch, ('list_materials', {'kind': 'knowledge'}), read, SUBMIT, read, SUBMIT)
    complete = planner.complete

    def malformed(config, request):
        response = complete(config, request)
        if len(requests) == 2:
            calls = response.message['tool_calls']
            if fault == 'duplicate':
                calls[0]['id'] = '1'
            elif fault == 'batch':
                calls.append({**calls[0], 'id': 'another'})
            elif fault == 'invalid_type':
                calls[0]['type'] = 'other'
            else:
                calls[0]['function']['name'] = 'advance'
        return response

    monkeypatch.setattr(planner, 'complete', malformed)
    assert planner.select_materials(CONFIG, {}, KNOWLEDGE, [])['knowledge'] == KNOWLEDGE
    assert len(requests) == 5
    assert requests[2].messages[-1]['role'] == 'user'
    assert not json.loads(requests[2].messages[-1]['content'])['ok']
    assert not json.loads(requests[3].messages[-1]['content'])['ok']


def test_private_fields_are_removed_before_read_and_return(monkeypatch):
    rows = [{**KNOWLEDGE[0], 'history': 'PRIVATE', 'raw': 'RAW_PRIVATE'}]
    requests = simulate(monkeypatch, ('read_materials', {'refs': ['k1']}), SUBMIT)
    result = planner.select_materials(CONFIG, {}, rows, [])
    assert 'PRIVATE' not in str(result)
    assert 'PRIVATE' not in requests[1].messages[-1]['content']
    assert rows[0]['history'] == 'PRIVATE'


def test_nested_profile_objects_never_reach_model(monkeypatch):
    profile = [{'name': 'skill', 'summary': 'summary',
                'evidence': [{'summary': {'messages': 'SECRET'}}, ['SECRET'],
                             {'summary': 'safe', 'source_message_ids': ['SECRET']}],
                'strengths': ['safe'], 'ended_at': {'messages': 'SECRET'}}]
    requests = simulate(monkeypatch, ('read_materials', {'refs': ['p1']}),
                        ('submit_selection', {'knowledge_refs': [], 'guidance': 'done'}))
    planner.select_materials(CONFIG, {}, [], profile)
    assert 'SECRET' not in str(requests)
    assert 'safe' in requests[1].messages[-1]['content']


@pytest.mark.parametrize(('refs', 'error'), [
    (['k1', 'k1'], '重复的知识编号：k1'),
    (['k2'], '未读取的知识编号：k2'),
    (['p1', 'k9'], '无效的知识编号：p1、k9'),
    (['k2', 'k1', 'k1', 'k2', 'p1'], '重复的知识编号：k2、k1；未读取的知识编号：k2；无效的知识编号：p1'),
])
def test_submit_reports_all_problem_refs_and_allows_retry(monkeypatch, refs, error):
    requests = simulate(monkeypatch, ('read_materials', {'refs': ['k1', 'p1']}),
                        ('submit_selection', {'knowledge_refs': refs, 'guidance': '首次提交'}), SUBMIT)
    rows = [*KNOWLEDGE, {**KNOWLEDGE[0], 'id': 'second'}]
    result = planner.select_materials(CONFIG, {}, rows, PROFILE)
    feedback = json.loads(requests[2].messages[-1]['content'])
    assert feedback == {'ok': False, 'error': error, 'rounds_left': 6}
    assert result['knowledge'] == KNOWLEDGE
