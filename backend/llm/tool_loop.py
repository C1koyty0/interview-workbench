"""Run one tool per round with caller-supplied state, limits, and a terminal tool."""

import json
from collections.abc import Callable

from pydantic import ValidationError

from backend.llm.tools import Tool, ToolRegistry
from backend.llm.transport import ChatRequest, ChatResponse, LLMConfig

TOKEN_FIELDS = ('prompt_tokens', 'completion_tokens', 'total_tokens')


def empty_metrics() -> dict[str, int | None]:
    return dict.fromkeys((*TOKEN_FIELDS, 'calls'), 0)


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def run_tool_loop(config: LLMConfig, messages: list[dict], *, tools: ToolRegistry, terminal: Tool,
                  state: object, max_calls: int, max_context_chars: int, error_prefix: str,
                  complete: Callable[[LLMConfig, ChatRequest], ChatResponse]) -> tuple[dict, dict]:
    """Use the same registry for declarations and binding, allowing only the terminal tool on the last round."""
    if not any(tool is terminal for tool in tools):
        raise ValueError('terminal tool must be registered')
    terminal_only = ToolRegistry(terminal)
    metrics = empty_metrics()
    seen = set()
    for remaining in range(max_calls, 0, -1):
        registry = tools if remaining > 1 else terminal_only
        params = {'tools': registry.definitions(), 'tool_choice': 'auto', 'max_tokens': 4096}
        if len(compact_json(messages)) > max_context_chars:
            raise ValueError(f'{error_prefix}_context_budget')
        response = complete(config, ChatRequest(messages, params))
        metrics['calls'] = max_calls - remaining + 1
        for key in TOKEN_FIELDS:
            value = response.usage.get(key)
            if type(value) is not int or value < 0:
                metrics[key] = None
            elif metrics[key] is not None:
                metrics[key] += value
        if response.finish_reason in {'length', 'content_filter'} or response.message.get('refusal'):
            raise ValueError(f'{error_prefix}_incomplete')
        calls = response.message.get('tool_calls')
        try:
            if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
                raise ValueError('请仅提交一次工具调用')
            raw_id = calls[0].get('id')
            if isinstance(raw_id, str):
                if raw_id in seen:
                    raise ValueError('duplicate tool call id')
                seen.add(raw_id)
            call = registry.bind(calls[0])
        except ValueError as exc:
            # Send validation feedback without replaying malformed tool calls to the provider.
            if isinstance(exc, ValidationError):
                errors = exc.errors(include_input=False, include_url=False)[:3]
                detail = '请修正工具参数 ' + ', '.join(f"{e['loc']} {e['type']}" for e in errors)
            else:
                detail = str(exc)
            feedback = {'ok': False, 'error': detail, 'rounds_left': remaining - 1}
            messages = [*messages, {'role': 'user', 'content': compact_json(feedback)}]
            continue
        try:
            result = call.execute(state)
            if call.tool is terminal:
                return result, metrics
            feedback = {'ok': True, 'result': result}
        except ValueError as exc:
            feedback = {'ok': False, 'error': str(exc)}
        feedback['rounds_left'] = remaining - 1
        messages = [*messages, {**response.message, 'role': 'assistant'},
                    {'role': 'tool', 'tool_call_id': call.id, 'content': compact_json(feedback)}]
    raise ValueError(f'{error_prefix}_round_budget')
