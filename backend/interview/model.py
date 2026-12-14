"""提供面试轮次专用的模型参数。将 turn_parameters(config) 的结果合入请求参数。"""

from urllib.parse import urlparse

from backend.llm.transport import LLMConfig


def turn_parameters(config: LLMConfig) -> dict:
    # DeepSeek's documented thinking/tool protocol includes reasoning_content in
    # every subsequent tool request. Runtime retains the raw assistant message.
    if urlparse(config.endpoint).hostname == 'api.deepseek.com' and config.model in {
        'deepseek-flash', 'deepseek-v4-pro',
    }:
        return {'thinking': {'type': 'enabled'}, 'reasoning_effort': 'high'}
    return {}
