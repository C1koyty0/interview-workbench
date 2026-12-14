"""按名称加载和校验提示词。即时使用调用 load_prompt，需要跨重试复用时调用 freeze_bundle。"""

import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile

from backend.config import settings
from backend.prompts.contracts import (
    PromptError, PromptSnapshot, PromptSupplier, PromptUnavailable, create_supplier,
)

logger = logging.getLogger('interview_workbench')
CATALOG = Path(__file__).with_name('templates') / 'published.json'


def published(name: str) -> PromptSnapshot:
    """从内置目录读取契约基准，不查询远端当前版本。"""
    data = json.loads(CATALOG.read_text(encoding='utf-8'))
    if name not in data:
        raise PromptError('unknown_prompt')
    return PromptSnapshot(name=name, supplier='phoenix', prompt_id=name,
                          version='published-' + hashlib.sha256(json.dumps(data[name], sort_keys=True).encode()).hexdigest(),
                          source='builtin', **data[name])


def validate_contract(prompt: PromptSnapshot, expected: PromptSnapshot) -> None:
    """对照内置契约检查供应方返回的模板是否可用。"""
    if prompt.name != expected.name or set(prompt.variables) != set(expected.variables) or [
        (m.slot, m.role) for m in prompt.messages] != [(m.slot, m.role) for m in expected.messages]:
        raise PromptError('template_contract')


class PromptLoader:
    def __init__(self, supplier: PromptSupplier, namespace: str, cache_dir: Path, tag: str = 'production',
                 supplier_name: str = 'phoenix'):
        self.supplier, self.namespace, self.cache_dir, self.tag = supplier, namespace, cache_dir, tag
        self.supplier_name = supplier_name

    def _path(self, name: str, selector: str) -> Path:
        key = hashlib.sha256(json.dumps([self.namespace, name, selector]).encode()).hexdigest()
        return self.cache_dir / (key + '.json')

    def _save(self, prompt: PromptSnapshot, selector: str) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._path(prompt.name, selector)
        fd, temp = tempfile.mkstemp(dir=self.cache_dir, prefix='.prompt-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(prompt.model_dump_json())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def load(self, name: str, *, version: str | None = None) -> PromptSnapshot:
        """按标签或指定版本获取快照，仅供应方暂时不可用时尝试本地回退。"""
        expected = published(name).model_copy(update={'supplier': self.supplier_name})
        selector = 'version:' + version if version else self.tag
        try:
            prompt = self.supplier.fetch(name, tag=self.tag, version=version)
            validate_contract(prompt, expected)
            if prompt.supplier != expected.supplier or prompt.selector != selector or (version and prompt.version != version):
                raise PromptError('version_contract')
        except PromptUnavailable:
            try:
                prompt = PromptSnapshot.model_validate_json(self._path(name, selector).read_text())
                validate_contract(prompt, expected)
                if prompt.selector != selector or prompt.supplier != expected.supplier or (version and prompt.version != version):
                    raise ValueError('cache_identity')
                prompt = prompt.model_copy(update={'source': 'cache'})
            except (OSError, ValueError, PromptError):
                if version or self.tag != 'production':
                    raise PromptUnavailable('no_fallback') from None
                prompt = expected.model_copy(update={'selector': selector})
            logger.warning('Prompt fallback name=%s source=%s version=%s', name, prompt.source, prompt.version)
            return prompt
        try:
            self._save(prompt, selector)
            self._save(prompt.model_copy(update={'selector': 'version:' + prompt.version}), 'version:' + prompt.version)
        except OSError:
            logger.warning('Prompt cache write failed name=%s', name)
        return prompt


def get_loader() -> PromptLoader:
    return PromptLoader(create_supplier(), settings.prompt_supplier + ':' + settings.phoenix_registry_url.rstrip('/'),
                        settings.data_dir / 'prompt-cache', settings.prompt_tag, settings.prompt_supplier)


def load_prompt(name: str, *, version: str | None = None) -> PromptSnapshot:
    return get_loader().load(name, version=version)


def freeze_bundle(name: str) -> dict:
    """同时保存业务模板和 JSON 修复模板，返回可持久化的字典。"""
    return {'base': load_prompt(name).model_dump(mode='json'),
            'repair': load_prompt('structured-json-repair').model_dump(mode='json')}


def prompt_arguments(bundle: dict, values: dict[str, str] | None = None) -> tuple[str, str]:
    """从冻结模板渲染 system 和 user 两段文本，可直接解包传给 chat_json。"""
    messages = PromptSnapshot.model_validate(bundle['base']).render(values)
    if len(messages) != 2 or [m['role'] for m in messages] != ['system', 'user']:
        raise PromptError('json_message_contract')
    return messages[0]['content'], messages[1]['content']
