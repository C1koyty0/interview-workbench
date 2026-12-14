"""为需要 JSON 对象的任务提供 chat_json。只解析已有文本时调用 parse_json_object。"""

import json
import logging
import re

from backend.prompts.loader import load_prompt
from backend.prompts.contracts import PromptSnapshot
from backend.tracing import traced
from backend.config import settings
from backend.llm.diagnostics import record_failure
from backend.llm.transport import ChatRequest, LLMConfig, complete


logger = logging.getLogger("interview_workbench")


def parse_json_object(content: str) -> dict:
    """接受纯 JSON 或 Markdown 代码块，顶层不是对象时抛出 ValueError。"""
    content = content.strip()
    fence = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\n?```", content, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        content = fence.group(1).strip()
    result = json.loads(content)
    if not isinstance(result, dict):
        raise ValueError("返回值必须为 JSON 对象")
    return result


def configured_llm() -> LLMConfig:
    return LLMConfig(
        endpoint=settings.openai_base_url, api_key=settings.openai_api_key,
        model=settings.openai_model,
    )


# 传入系统提示和用户内容，返回解析后的字典。设 repair=False 可禁用模型修复。
@traced('chat_json')
def chat_json(system: str, user: str | list[dict], max_tokens: int = 1800,
              *, config: LLMConfig | None = None, repair: bool = True, prompt_bundle: dict | None = None) -> dict:
    config = config or configured_llm()
    if not config.api_key:
        raise RuntimeError("未配置 INTERVIEW_WORKBENCH_OPENAI_API_KEY")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    repair_prompt = (PromptSnapshot.model_validate(prompt_bundle['repair']) if prompt_bundle else
                     load_prompt('structured-json-repair')) if repair else None
    base_refs = (PromptSnapshot.model_validate(prompt_bundle['base']).reference(),) if prompt_bundle else ()
    attempts = 2 if repair else 1
    for attempt in range(attempts):
        refs = base_refs + ((repair_prompt.reference(),) if attempt else ())
        request = ChatRequest(messages, {
            "response_format": {"type": "json_object"}, "temperature": 0.2, "max_tokens": max_tokens,
        }, refs)
        result = complete(config, request)
        details = (f"finish_reason={result.finish_reason!r}, max_tokens={max_tokens}, "
                   f"completion_tokens={result.usage.get('completion_tokens')}")
        if result.message.get("refusal") or result.finish_reason == "content_filter":
            record_failure(stage='structured_output', request=request, response=result, model=config.model,
                           secrets=(config.api_key,), context={'attempt': attempt + 1, 'reason': 'refusal'})
            raise RuntimeError(f"模型拒绝生成内容或触发内容过滤；{details}")
        if result.finish_reason == "length":
            error = f"模型输出被截断（达到 token 上限）；{details}"
        elif not isinstance(result.content, str) or not result.content.strip():
            error = f"模型没有返回文本内容；{details}"
        else:
            try:
                return parse_json_object(result.content)
            except (ValueError, TypeError):
                error = f"模型返回的内容不是有效 JSON 对象；{details}"
        record_failure(stage='structured_output', request=request, response=result, model=config.model,
                       secrets=(config.api_key,), context={'attempt': attempt + 1, 'reason': error})
        logger.warning("模型结构化输出失败 attempt=%s %s", attempt + 1, error)
        if attempt == attempts - 1:
            suffix = "；自动重试后仍失败，可稍后重试" if repair else ""
            raise RuntimeError(error + suffix)
        if result.finish_reason == "length":
            max_tokens = min(max(max_tokens * 2, 4096), 16000)
        messages = [
            {"role": "system", "content": system + repair_prompt.render()[0]['content']},
            {"role": "user", "content": user},
        ]
    raise AssertionError("unreachable")
