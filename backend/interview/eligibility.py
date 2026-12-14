"""为各点评任务统一判定哪些问题有可用的回答证据。"""

import json
from dataclasses import replace

from backend.llm.transport import ChatRequest, complete
from backend.interview.model import turn_parameters
from backend.interview.review_calls import call_review, ReviewInputConflict, ValidationFeedback
from backend.prompts.contracts import PromptSnapshot


def classify_evidence(data: dict, config, template: dict, *, previous_attempt: dict | None = None,
                      on_failure=None) -> list[str]:
    """根据冻结对话返回通过校验的问题 ID 列表，重试时可传入 previous_attempt。"""
    prompt = PromptSnapshot.model_validate(template)
    from backend.interview.context import MAX_CONTEXT_CHARS
    payload = json.dumps(data, ensure_ascii=False)
    if len(payload) > MAX_CONTEXT_CHARS:
        raise ValueError('context_budget')
    candidates = {m['question_id'] for m in data['messages']
                  if m['role'] == 'assistant' and m.get('question_id') and m.get('kind') != 'end'}
    def validate(value):
        if 'input_issue' in value:
            raise ReviewInputConflict(json.dumps(value['input_issue'], ensure_ascii=False))
        ids = value.get('answered_question_ids')
        if not isinstance(ids, list):
            raise ValidationFeedback('answered_question_ids: 必须为问题 ID 字符串数组')
        invalid = [item for item in ids if not isinstance(item, str) or item not in candidates]
        if invalid:
            raise ValidationFeedback('answered_question_ids: 存在不属于候选问题的引用：' +
                                     json.dumps(invalid, ensure_ascii=False) + '；允许引用：' +
                                     json.dumps(sorted(candidates), ensure_ascii=False))
        duplicates = sorted({item for item in ids if ids.count(item) > 1})
        if duplicates:
            raise ValidationFeedback('answered_question_ids: 重复引用：' + json.dumps(duplicates, ensure_ascii=False))
        return ids

    request = ChatRequest(prompt.render({'payload': payload}), {
        'response_format': {'type': 'json_object'}, 'max_tokens': 8192, 'temperature': 0,
        **turn_parameters(config),
    }, (prompt.reference(),))
    result, _ = call_review(replace(config, timeout=max(config.timeout, 240)), request, validate,
                            context={'task': 'eligibility'}, previous_attempt=previous_attempt,
                            on_failure=on_failure, complete_fn=complete)
    return result
