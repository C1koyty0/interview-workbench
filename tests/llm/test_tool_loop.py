import json

import pytest
from pydantic import TypeAdapter

from backend.llm.tool_loop import run_tool_loop
from backend.llm.tools import Tool, ToolRegistry
from backend.llm.transport import ChatResponse, LLMConfig


def test_caller_controls_terminal_tool_and_state():
    state = []

    def append(args, values):
        values.append(args['value'])
        return {'size': len(values)}

    add = Tool('append', '追加', TypeAdapter(dict[str, int]), append)
    finish = Tool('finish', '求和', TypeAdapter(dict[str, int]), lambda _, values: {'sum': sum(values)})
    options = dict(tools=ToolRegistry(add, finish), terminal=finish, state=state,
                   max_calls=2, max_context_chars=5000, error_prefix='example')
    config = LLMConfig('unused', 'unused')

    def complete(_, request):
        if not state:
            name, args = 'append', {'value': 7}
        else:
            assert request.parameters['tools'] == [finish.definition()]
            assert json.loads(request.messages[-1]['content'])['result'] == {'size': 1}
            name, args = 'finish', {}
        call = {'id': name, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}
        return ChatResponse({'tool_calls': [call]}, 'tool_calls', {}, None, None)

    with pytest.raises(ValueError, match='terminal tool must be registered'):
        run_tool_loop(config, [], complete=complete, **{**options, 'tools': ToolRegistry(add)})
    assert not state
    result, metrics = run_tool_loop(config, [], complete=complete, **options)
    assert result == {'sum': 7}
    assert metrics['calls'] == 2
