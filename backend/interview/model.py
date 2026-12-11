"""Verified interviewer-specific provider parameters; transport stays neutral."""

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
