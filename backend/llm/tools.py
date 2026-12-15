"""通过同一份工具定义生成请求并绑定调用。执行时机、权限和事务由使用方决定。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from openai.types.chat import ChatCompletionMessageFunctionToolCall
from pydantic import TypeAdapter

T = TypeVar('T')


@dataclass(frozen=True)
class Tool(Generic[T]):
    name: str
    description: str
    arguments: TypeAdapter[T]
    execute: Callable[..., dict]
    parameters: dict | None = None

    def definition(self) -> dict:
        return {'type': 'function', 'function': {
            'name': self.name, 'description': self.description,
            'parameters': self.parameters if self.parameters is not None else self.arguments.json_schema(),
        }}


@dataclass(frozen=True)
class ToolCall(Generic[T]):
    id: str
    tool: Tool[T]
    arguments: T

    def execute(self, *args: Any, **kwargs: Any) -> dict:
        return self.tool.execute(self.arguments, *args, **kwargs)


class ToolRegistry:
    def __init__(self, *tools: Tool):
        self._tools = {tool.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise ValueError('duplicate tool name')

    def __iter__(self):
        return iter(self._tools.values())

    def definitions(self) -> list[dict]:
        return [tool.definition() for tool in self._tools.values()]

    def bind(self, raw: dict) -> ToolCall:
        call = ChatCompletionMessageFunctionToolCall.model_validate(raw, strict=True)
        if not call.id.strip():
            raise ValueError('tool call requires a nonempty id')
        tool = self._tools.get(call.function.name)
        if tool is None:
            raise ValueError('unknown tool; use ' + ', '.join(self._tools))
        arguments = tool.arguments.validate_json(call.function.arguments, strict=True)
        return ToolCall(call.id, tool, arguments)
