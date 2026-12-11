"""Bounded review-output repair, independent of persistence and review policy."""

from copy import deepcopy
import json
from typing import Any, Callable

from backend.interview.context import MAX_CONTEXT_CHARS
from backend.llm.transport import ChatRequest, ChatResponse, LLMConfig, complete
from backend.llm.diagnostics import record_failure
from backend.llm.structured_output import parse_json_object


MAX_ATTEMPTS = 3


class ValidationFeedback(ValueError):
    """A concrete output-contract violation that the model can correct."""


class ReviewInputConflict(Exception):
    """The frozen input contract conflicts with evidence; do not invent a repair."""


class ReviewResponseError(Exception):
    pass


class ReviewContextBudget(Exception):
    pass


class ReviewCallError(Exception):
    def __init__(self, category: str, *, repair_state: dict, request: ChatRequest,
                 response: ChatResponse | None = None):
        super().__init__(category)
        self.category = category
        self.repair_state = repair_state
        self.request = request
        self.response = response


def _feedback(error: ValueError) -> str:
    if isinstance(error, json.JSONDecodeError):
        return (f'JSON 解析失败：{error.msg}；行 {error.lineno}，列 {error.colno}，'
                f'字符位置 {error.pos}')
    if callable(getattr(error, 'errors', None)):
        return json.dumps([
            {'path': list(item['loc']), 'reason': item['msg'], 'type': item['type']}
            for item in error.errors()
        ], ensure_ascii=False)
    return str(error)


def call_review(config: LLMConfig, request: ChatRequest, validate: Callable[[dict], Any], *,
                context: dict | None = None, previous_attempt: dict | None = None,
                on_failure: Callable[[dict], None] | None = None,
                complete_fn: Callable | None = None) -> tuple[Any, ChatResponse]:
    """Return validated output, or a private repair snapshot after at most 3 calls.

    The owner stores snapshots and decides when a manual retry is appropriate.
    A retry resumes the last output/error instead of regenerating the same input.
    """
    messages = deepcopy((previous_attempt or {}).get('messages', request.messages))
    invoke = complete_fn or complete
    for attempt in range(MAX_ATTEMPTS):
        current = ChatRequest(messages, request.parameters, request.prompt_refs)
        response = None
        repairable = False
        try:
            if len(json.dumps(messages, ensure_ascii=False)) > MAX_CONTEXT_CHARS:
                raise ReviewContextBudget('context_budget')
            response = invoke(config, current)
            if response.finish_reason in {'length', 'content_filter'} or response.message.get('refusal'):
                raise ReviewResponseError('invalid_response:' + str(response.finish_reason))
            if response.message.get('tool_calls'):
                raise ReviewResponseError('unexpected_tool_calls')
            if not isinstance(response.content, str) or not response.content.strip():
                raise ValidationFeedback('content: 必须返回非空 JSON 对象')
            result = validate(parse_json_object(response.content))
            return result, response
        except ValueError as exc:
            detail = _feedback(exc)
            repairable = response is not None
            category = 'validation_failed' if repairable else 'request_failed'
            if repairable:
                # Preserve provider-required fields, including private reasoning.
                assistant = deepcopy(response.message)
                assistant.setdefault('role', 'assistant')
                messages = [*messages, assistant, {'role': 'user', 'content': json.dumps({
                    'review_validation_error': {'reason': detail},
                    'instruction': '修正上一份输出并返回完整 JSON，不只返回差异。若输入资格与原文矛盾，'
                                   '返回 input_issue（reason、question_ids），不要补占位评价。',
                }, ensure_ascii=False)}]
            error = exc
        except Exception as exc:
            detail = str(exc) if isinstance(exc, (ReviewInputConflict, ReviewResponseError, ReviewContextBudget)) else type(exc).__name__
            category = ('input_conflict' if isinstance(exc, ReviewInputConflict) else
                        'invalid_response' if isinstance(exc, ReviewResponseError) else
                        'context_budget' if isinstance(exc, ReviewContextBudget) else 'request_failed')
            error = exc
        state = {'messages': deepcopy(messages), 'error': detail, 'category': category,
                 'last_output': deepcopy(response.message) if response else None}
        record_failure(stage='interview.review', request=current, response=response, error=error,
                       model=config.model, secrets=(config.api_key,),
                       context={**(context or {}), 'attempt': attempt + 1, 'reason': detail})
        if on_failure:
            on_failure(deepcopy(state))
        if not repairable or attempt + 1 == MAX_ATTEMPTS:
            raise ReviewCallError(category, repair_state=state, request=current, response=response) from error
    raise AssertionError('unreachable')
