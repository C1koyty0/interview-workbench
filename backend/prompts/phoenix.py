"""封装 Phoenix REST 请求。业务读取通过 loader，发布操作由 registry 发起。"""

from urllib.parse import quote, urlsplit

import httpx

from backend.prompts.contracts import PromptError, PromptSnapshot, PromptUnavailable


class PhoenixPromptSupplier:
    def __init__(self, base_url: str, key: str = '', timeout: float = 2):
        self.base_url = base_url.rstrip('/')
        self.key = key
        self.timeout = timeout

    def request(self, method: str, path: str, **kwargs):
        headers = {'Authorization': 'Bearer ' + self.key} if self.key else {}
        try:
            with httpx.Client(timeout=self.timeout, trust_env=urlsplit(self.base_url).hostname not in
                              {'localhost', '127.0.0.1', '::1'}) as client:
                response = client.request(method, self.base_url + '/v1' + path, headers=headers, **kwargs)
        except httpx.TransportError:
            raise PromptUnavailable('registry_unavailable') from None
        if response.status_code == 429 or response.status_code >= 500:
            raise PromptUnavailable('registry_unavailable')
        if response.status_code == 404:
            raise PromptError('not_found')
        if response.status_code in {401, 403}:
            raise PromptError('authentication')
        if response.is_error:
            raise PromptError('registry_request')
        if response.status_code == 204:
            return None
        try:
            return response.json()
        except ValueError:
            raise PromptError('registry_response') from None

    def fetch(self, name: str, *, tag: str, version: str | None = None) -> PromptSnapshot:
        """按标签或指定版本读取提示词并转换为统一快照。"""
        path = ('/prompt_versions/' + quote(version, safe='') if version else
                '/prompts/' + quote(name, safe='') + '/tags/' + quote(tag, safe=''))
        data = self.request('GET', path)
        try:
            data = data['data']
            metadata = data['metadata']['interview_workbench']
            if metadata['name'] != name or data['template_format'] != 'MUSTACHE' or data['template']['type'] != 'chat':
                raise ValueError('unsupported_template')
            messages = data['template']['messages']
            slots = metadata['slots']
            if len(messages) != len(slots) or (version and data['id'] != version):
                raise ValueError('version_contract')
            normalized = []
            for message, slot in zip(messages, slots):
                content = message['content']
                if isinstance(content, list):
                    if any(part.get('type') != 'text' for part in content):
                        raise ValueError('unsupported_content')
                    content = ''.join(part['text'] for part in content)
                normalized.append({'role': message['role'], 'content': content, 'slot': slot})
            return PromptSnapshot(name=name, supplier='phoenix', prompt_id=metadata['prompt_id'],
                                  version=data['id'], messages=normalized, variables=metadata['variables'],
                                  selector='version:' + version if version else tag)
        except (KeyError, TypeError, ValueError):
            raise PromptError('invalid_template') from None

    def version_payload(self, prompt: PromptSnapshot, *, model_name: str, model_provider: str) -> dict:
        """将快照转换为创建版本所需的请求体，本方法不发送请求。"""
        return {'model_provider': model_provider, 'model_name': model_name,
                'template_type': 'CHAT', 'template_format': 'MUSTACHE',
                'invocation_parameters': {'type': model_provider.lower(), model_provider.lower(): {}},
                'template': {'type': 'chat', 'messages': [
                    {'role': m.role, 'content': m.content} for m in prompt.messages]},
                'metadata': {'interview_workbench': {'name': prompt.name, 'prompt_id': prompt.name,
                             'slots': [m.slot for m in prompt.messages], 'variables': list(prompt.variables)}}}
