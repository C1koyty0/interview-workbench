"""构建面试模型请求。调用 FullHistoryContextBuilder().build(state, now) 获取尚未发送的 ChatRequest。"""

import json
from datetime import datetime
from typing import Protocol

from backend.interview.state import ActiveInterview
from backend.llm.transport import ChatRequest
from backend.prompts.loader import load_prompt
from backend.prompts.contracts import PromptSnapshot


OUTPUT_TOKENS = 8192
# Explicit local ceiling, preserving full history. Actual provider windows vary.
MAX_CONTEXT_CHARS = 180000


class ContextBuilder(Protocol):
    def build(self, state: ActiveInterview, now: datetime) -> ChatRequest: ...


class FullHistoryContextBuilder:
    def build(self, state: ActiveInterview, now: datetime) -> ChatRequest:
        """合并工具历史和待处理回答，加入计时与考察进度。超出字符预算时拒绝截断历史。"""
        from copy import deepcopy
        from backend.interview.updates import TOOLS

        elapsed = max(0, (now - state.started_at).total_seconds()) if state.started_at else 0
        if state.turn_prompt is None:
            state.turn_prompt = load_prompt('interview-agent-tools-turn').model_dump(mode='json')
        prompt = PromptSnapshot.model_validate(state.turn_prompt)
        if prompt.name != 'interview-agent-tools-turn':
            from backend.interview.tool_loop import ReplyOutputError
            raise ReplyOutputError('面试工具契约已升级，请结束本场并重新开始')
        plan = deepcopy(state.plan)
        for index, question in enumerate(plan.get('questions', []), 1):
            if question.pop('knowledge_ids', None):
                question['plan_ref'] = f'P{index}'
        messages = prompt.render({'plan': json.dumps(plan, ensure_ascii=False)})
        history = deepcopy(state.protocol)
        # Protocol has tool calls/results, while public messages contain candidate text only.
        pending = [m for m in state.messages if m['role'] == 'user'
                   and m.get('request_id') not in {p.get('_request_id') for p in history}]
        for item in pending:
            history.append({'role': 'user', 'content': item['content'], '_request_id': item.get('request_id')})
        budget = {'elapsed_minutes': int(elapsed // 60),
                  'deadline_at': state.deadline_at.isoformat() if state.deadline_at else None,
                  'timing': '已超过60分钟，优先收束' if elapsed >= 3600 else
                            '未到30分钟，仅用户主动结束可收尾' if elapsed < 1800 else '可按覆盖情况结束',
                  'examination': model_examination(state.examination),
                  'message_references': [{'id': m['id'], 'role': m['role'],
                                          'main_question_id': m.get('main_question_id')} for m in state.messages if m['role'] == 'user']}
        block = '\n<runtime_state>\n' + json.dumps(budget, ensure_ascii=False) + '\n</runtime_state>'
        users = [i for i, item in enumerate(history) if item['role'] == 'user' and '_request_id' in item]
        if users:
            history[users[-1]]['content'] += block
        else:
            messages[0]['content'] += '\n开场初始状态：' + block
        messages += [{k: v for k, v in item.items() if not k.startswith('_')} for item in history]
        if len(json.dumps(messages, ensure_ascii=False)) > MAX_CONTEXT_CHARS:
            raise ValueError("context_budget")
        return ChatRequest(messages, {"max_tokens": OUTPUT_TOKENS, "tools": TOOLS.definitions(),
                                      "tool_choice": "auto"}, (prompt.reference(),))


def model_examination(examination: dict) -> dict:
    """只投影模型推进面试所需的题目字段和当前步骤。"""
    keys = ('id', 'dimension_id', 'objective', 'question', 'pending_points', 'assessment')
    result = {'questions': [{key: q[key] for key in keys if key in q}
                            for q in examination.get('questions', [])]}
    if 'step' in examination:
        result['step'] = examination['step']
    return result
