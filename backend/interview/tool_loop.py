"""执行有次数限制的面试工具循环，由会话层提供模型调用和状态发布回调。"""

import copy
import json
from collections.abc import Callable

from pydantic import ValidationError

from backend.interview.context import MAX_CONTEXT_CHARS
from backend.interview.telemetry import context_attributes, record_update_discarded
from backend.interview.updates import SCHEMAS, Operation, apply_update
from backend.interview.state import ActiveInterview
from backend.llm.transport import ChatRequest, LLMConfig
from backend.llm.diagnostics import record_failure
from backend.tracing import span

MAX_OPERATIONS = 12
MAX_CORRECTIONS = 3


class ReplyOutputError(ValueError):
    def __init__(self, detail: str):
        self.detail = detail
        super().__init__('invalid_reply')


def run_tools(request: ChatRequest, state: ActiveInterview, request_id: str, *, config: LLMConfig,
              complete: Callable, current: Callable, publish: Callable, make_message: Callable,
              now: Callable, log_failure: Callable) -> tuple[Operation, str]:
    """处理工具调用及纠错，返回待提交的推进操作和对应的工具调用 ID。"""
    known = {p.get('_request_id') for p in state.protocol}
    for item in state.messages:
        if item['role'] == 'user' and item.get('request_id') not in known:
            state.protocol.append({'role': 'user', 'content': item['content'],
                                   '_request_id': item.get('request_id')})
    corrections = operations = 0
    while operations < MAX_OPERATIONS:
        current()
        if len(json.dumps(request.messages, ensure_ascii=False)) > MAX_CONTEXT_CHARS:
            raise ValueError('context_budget')
        with span('interview.model_attempt', attributes=context_attributes(
                state, request, request_id, operations + corrections + 1)):
            response = complete(config, request)
        if response.finish_reason in {'length', 'content_filter'} or response.message.get('refusal'):
            raise ReplyOutputError(log_failure(state.id, request_id, ValueError(), response))
        assistant = {**response.message, 'role': 'assistant'}
        calls = assistant.get('tool_calls') or []
        try:
            if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
                raise ValueError('Return exactly one maintain_state or advance tool call; no separate visible reply.')
            call = calls[0]
            if not isinstance(call.get('id'), str) or not call['id']:
                raise ValueError('tool call requires a nonempty id')
            if call['id'] in {p.get('tool_call_id') for p in state.protocol}:
                raise ValueError('tool call id already used; submit a fresh call id')
            function = call.get('function') or {}
            if function.get('name') not in SCHEMAS:
                raise ValueError('unknown tool; use maintain_state or advance')
            operation = SCHEMAS[function['name']].validate_python(json.loads(function['arguments']))
            if request_id == 'opening' and operation.status != 'main_question':
                raise ValueError('opening requires advance(main_question)')
            if operation.status == 'end' and operation.extra.reason == 'agent_decided':
                if not state.started_at or (now() - state.started_at).total_seconds() < 1800:
                    raise ValueError('agent_decided end requires 30 elapsed minutes; user_requested is immediate')
            apply_update(copy.deepcopy(state), operation, make_message)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            with span('interview.update_rejected', 'TOOL', {
                'session.id': state.id, 'interview.request_id': request_id,
                'interview.attempt': operations + corrections + 1, 'interview.applied': False,
                'interview.tool_call_ids': [c['id'] for c in calls
                                          if isinstance(c, dict) and isinstance(c.get('id'), str)]
                                         if isinstance(calls, list) else [],
                'error.type': type(exc).__name__,
            }):
                pass
            detail = (str(exc.errors(include_input=False, include_url=False))
                      if isinstance(exc, ValidationError) else str(exc))
            record_failure(stage='interview.reply', request=request, response=response, error=exc,
                           model=config.model, secrets=(config.api_key,),
                           context={'session_id': state.id, 'request_id': request_id,
                                    'attempt': operations + corrections + 1})
            log_failure(state.id, request_id, exc, response)
            if (isinstance(calls, list) and calls and all(
                    isinstance(c, dict) and isinstance(c.get('id'), str) and c['id'] for c in calls)
                    and len({c['id'] for c in calls}) == len(calls)):
                feedback = [{'role': 'tool', 'tool_call_id': c['id'], 'content': json.dumps({
                    'ok': False, 'applied': False, 'error': detail}, ensure_ascii=False)} for c in calls]
            else:
                assistant.pop('tool_calls', None)
                if not isinstance(assistant.get('content'), str):
                    assistant['content'] = '[invalid assistant output: no usable tool call]'
                feedback = [{'role': 'user', 'content': 'Protocol error (nothing applied): ' + detail}]
            state.protocol.extend([{**assistant, '_turn_request_id': request_id}, *feedback])
            corrections += 1
            if corrections >= MAX_CORRECTIONS:
                raise ReplyOutputError('工具参数修正预算已耗尽，已成功的状态更新仍保留') from None
            request = ChatRequest([*request.messages, assistant, *feedback], request.parameters, request.prompt_refs)
            continue
        with span('interview.update_validated', 'TOOL', {
            'session.id': state.id, 'interview.request_id': request_id,
            'interview.action': operation.status, 'interview.tool_call_id': call['id'],
            'interview.attempt': operations + corrections + 1,
            'interview.applied': False,
        }):
            pass
        state.protocol.append({**assistant, '_turn_request_id': request_id})
        reply = operation, call['id']
        if operation.status != 'maintain_state':
            return reply
        try:
            publish(reply)
        except ReplyOutputError:
            record_update_discarded(state.id, request_id, reply, 'turn_stopped_or_replaced')
            raise
        feedback = state.protocol[-1]
        operations += 1
        request = ChatRequest([*request.messages, assistant, feedback], request.parameters, request.prompt_refs)
    raise ReplyOutputError('本轮工具操作预算已耗尽，已成功的状态更新仍保留')
