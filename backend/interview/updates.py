"""定义面试工具允许的状态变更。调用 apply_update 在会话副本上应用操作，发布由会话层负责。"""

from copy import deepcopy
from collections.abc import Callable
from typing import Annotated, Literal
import uuid

from backend.interview.state import ActiveInterview

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

Text = Annotated[str, StringConstraints(min_length=1, max_length=16000, pattern=r'\S')]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Assessment(StrictModel):
    result: Literal['sufficient', 'needs_confirmation', 'not_assessed']
    summary: Text
    source_message_ids: list[str]


class StatePatch(StrictModel):
    pending_points: list[Text] = Field(default_factory=list)
    assessment: Assessment | None = None


class MaintainState(StrictModel):
    main_question_id: Text
    patch: StatePatch

    @property
    def status(self):
        return 'maintain_state'


class MainExtra(StrictModel):
    dimension_id: Text
    objective: Text
    question: Text


class FollowExtra(StrictModel):
    question: Text


class EndExtra(StrictModel):
    reason: Literal['user_requested', 'agent_decided']
    closing_text: Text


class MainUpdate(StrictModel):
    status: Literal['main_question']
    extra: MainExtra


class FollowUpdate(StrictModel):
    status: Literal['follow_up']
    extra: FollowExtra


class EndUpdate(StrictModel):
    status: Literal['end']
    extra: EndExtra


UPDATE = TypeAdapter(Annotated[MainUpdate | FollowUpdate | EndUpdate, Field(discriminator='status')])
SCHEMAS = {'maintain_state': TypeAdapter(MaintainState), 'advance': UPDATE}
TOOLS = [
    {'type': 'function', 'function': {
        'name': 'maintain_state',
        'description': '自主更新当前或历史主问题的考察记录，不发言。patch省略字段保持不变；pending_points=[]清空，assessment=null清空，assessment非空时整体替换。来源只能是本场用户消息，可跨主问题引用。成功后继续决定下一步。',
        'parameters': MaintainState.model_json_schema(),
    }},
    {'type': 'function', 'function': {
        'name': 'advance',
        'description': '提交一个主问题(main_question)、当前主问题追问(follow_up)，或结束(end)。不修改考察记录，也不要求预先维护状态；成功后等待用户或结束。',
        'parameters': {'type': 'object', 'properties': {
            'status': {'type': 'string', 'enum': ['main_question', 'follow_up', 'end']},
            'extra': {'anyOf': [model.model_json_schema() for model in (MainExtra, FollowExtra, EndExtra)]},
        }, 'required': ['status', 'extra'], 'additionalProperties': False},
    }},
]


Operation = MaintainState | MainUpdate | FollowUpdate | EndUpdate


def apply_update(state: ActiveInterview, update: Operation, make_message: Callable) -> dict:
    """校验并修改传入状态，需要新增消息时调用 make_message，返回写入工具历史的结果。"""
    progress = deepcopy(state.examination)
    questions = progress.setdefault('questions', [])
    if isinstance(update, MaintainState):
        target = next((q for q in questions if q['id'] == update.main_question_id), None)
        if target is None:
            raise ValueError('main_question_id must reference an existing main question')
        fields = update.patch.model_fields_set
        if not fields:
            raise ValueError('patch must contain pending_points or assessment')
        if 'pending_points' in fields:
            target['pending_points'] = list(update.patch.pending_points)
        if 'assessment' in fields:
            assessment = update.patch.assessment
            if assessment is None:
                target.pop('assessment', None)
            else:
                sources = {m['id'] for m in state.messages if m['role'] == 'user'}
                if not set(assessment.source_message_ids) <= sources:
                    raise ValueError('source_message_ids must reference user messages from this interview')
                target['assessment'] = assessment.model_dump()
        state.examination = progress
        return {'ok': True, 'applied': True}
    current = questions[-1] if questions else None
    extra = update.extra
    if update.status == 'main_question':
        if extra.dimension_id not in {d['dimension'] for d in state.plan['dimensions']}:
            raise ValueError('dimension_id must reference a planned dimension name')
        current = {'id': str(uuid.uuid4()), 'dimension_id': extra.dimension_id,
                   'objective': extra.objective, 'question': extra.question, 'pending_points': []}
        questions.append(current)
    elif update.status == 'follow_up' and current is None:
        raise ValueError('follow_up requires a current main question; use main_question first')
    text = extra.closing_text if update.status == 'end' else extra.question
    item = make_message('assistant', text, finished=update.status == 'end')
    item['kind'] = update.status
    item['main_question_id'] = current['id'] if current else None
    if update.status == 'end':
        item.pop('question_id', None)
        progress['end_reason'] = extra.reason
    progress['step'] = update.status
    state.examination = progress
    state.messages.append(item)
    return {'ok': True, 'applied': True, 'main_question_id': item['main_question_id'], 'message_id': item['id']}
