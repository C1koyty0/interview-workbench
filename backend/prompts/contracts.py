"""定义提示词快照和供应方接口。使用快照的 render(values) 渲染消息。"""

import hashlib
import json
import re
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

TOKEN = re.compile(r'{{\s*([a-zA-Z_][a-zA-Z_0-9]*)\s*}}')


class PromptError(RuntimeError):
    def __init__(self, category: str):
        self.category = category
        super().__init__(f'提示词加载失败：{category}')


class PromptUnavailable(PromptError):
    """Only transient availability failures permit a fallback."""


class TemplateMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid', strict=True)
    role: Literal['system', 'user', 'assistant']
    content: str = Field(min_length=1)
    slot: str = Field(default='main', min_length=1)


class PromptSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid')
    name: str = Field(min_length=1)
    supplier: str = Field(min_length=1)
    prompt_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    messages: tuple[TemplateMessage, ...] = Field(min_length=1)
    variables: tuple[str, ...] = ()
    content_hash: str = ''
    selector: str = 'production'
    source: Literal['remote', 'cache', 'builtin', 'legacy'] = 'remote'

    @model_validator(mode='after')
    def validate_template(self):
        names = set()
        for message in self.messages:
            names.update(TOKEN.findall(message.content))
            remainder = TOKEN.sub('', message.content)
            if '{{' in remainder:
                raise ValueError('unsupported_template_expression')
        if names != set(self.variables) or len(self.variables) != len(set(self.variables)):
            raise ValueError('template_variable_contract')
        payload = {'messages': [m.model_dump() for m in self.messages], 'variables': sorted(self.variables)}
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if self.content_hash and self.content_hash != digest:
            raise ValueError('template_hash')
        object.__setattr__(self, 'content_hash', digest)
        return self

    def render(self, values: dict[str, str] | None = None, *, slots: tuple[str, ...] | None = None) -> list[dict]:
        """单次替换模板变量，变量值中的占位符不会被再次展开。"""
        values = values or {}
        if set(values) != set(self.variables) or any(not isinstance(v, str) for v in values.values()):
            raise PromptError('template_variables')
        if slots is not None and not set(slots) <= {m.slot for m in self.messages}:
            raise PromptError('template_slots')
        return [{'role': m.role, 'content': TOKEN.sub(lambda match: values[match[1]], m.content)}
                for m in self.messages if slots is None or m.slot in slots]

    def reference(self) -> dict:
        """返回用于追踪版本的元数据，不包含提示词正文。"""
        return {key: getattr(self, key) for key in
                ('name', 'supplier', 'prompt_id', 'version', 'content_hash', 'selector', 'source')}


class PromptSupplier(Protocol):
    def fetch(self, name: str, *, tag: str, version: str | None = None) -> PromptSnapshot: ...


def create_supplier():
    from backend.config import settings
    if settings.prompt_supplier == 'phoenix':
        from backend.prompts.phoenix import PhoenixPromptSupplier
        return PhoenixPromptSupplier(settings.phoenix_registry_url, settings.phoenix_registry_key,
                                     settings.prompt_timeout)
    raise PromptError('unknown_supplier')
