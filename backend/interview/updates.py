"""定义面试工具允许的状态变更。工具在会话副本上应用操作，发布由会话层负责。"""

from copy import deepcopy
from dataclasses import dataclass
from collections.abc import Callable
from typing import Annotated, Literal
import uuid

from backend.interview.state import ActiveInterview
from backend.llm.tools import Tool, ToolRegistry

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
    plan_ref: str | None = Field(default=None, description='仅在实际考察同一题的知识点时填写对应 plan_ref，另起主题时省略')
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


def maintain_state(update: MaintainState, state: ActiveInterview, make_message: Callable) -> dict:
    progress = deepcopy(state.examination)
    questions = progress.setdefault('questions', [])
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


def advance(update: MainUpdate | FollowUpdate | EndUpdate, state: ActiveInterview, make_message: Callable) -> dict:
    progress = deepcopy(state.examination)
    questions = progress.setdefault('questions', [])
    current = questions[-1] if questions else None
    extra = update.extra
    if update.status == 'main_question':
        if extra.dimension_id not in {d['dimension'] for d in state.plan['dimensions']}:
            raise ValueError('dimension_id must reference a planned dimension name')
        current = {'id': str(uuid.uuid4()), 'dimension_id': extra.dimension_id,
                   'objective': extra.objective, 'question': extra.question, 'pending_points': []}
        if extra.plan_ref is not None:
            planned = next((q for i, q in enumerate(state.plan['questions'], 1)
                            if extra.plan_ref == f'P{i}' and q.get('knowledge_ids')
                            and q['dimension'] == extra.dimension_id), None)
            if planned is None:
                raise ValueError('plan_ref must match a referenced question in this dimension')
            current['knowledge_ids'] = list(planned['knowledge_ids'])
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


@dataclass(frozen=True)
class InterviewTool(Tool):
    ends_turn: bool = False


# advance 的判别联合在部分兼容服务上需要以 object 为根节点。
TOOLS = ToolRegistry(
    InterviewTool(
        'maintain_state',
        '自主更新当前或历史主问题的考察记录，不发言。patch省略字段保持不变；pending_points=[]清空，assessment=null清空，assessment非空时整体替换。来源只能是本场用户消息，可跨主问题引用。成功后继续决定下一步。',
        TypeAdapter(MaintainState), maintain_state,
    ),
    InterviewTool(
        'advance',
        '提交一个主问题(main_question)、当前主问题追问(follow_up)，或结束(end)。不修改考察记录，也不要求预先维护状态；成功后等待用户或结束。',
        UPDATE, advance, ends_turn=True,
        parameters={'type': 'object', 'properties': {
            'status': {'type': 'string', 'enum': ['main_question', 'follow_up', 'end']},
            'extra': {'anyOf': [model.model_json_schema() for model in (MainExtra, FollowExtra, EndExtra)]},
        }, 'required': ['status', 'extra'], 'additionalProperties': False},
    ),
)
