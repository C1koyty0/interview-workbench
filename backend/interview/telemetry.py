"""记录面试请求和状态变更的追踪信息，只使用程序可观测的数据。"""

import hashlib
import json

from backend.tracing import span


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def context_attributes(state, request, request_id: str, attempt: int) -> dict:
    """统计本次请求的上下文规模并关联会话和尝试次数。"""
    attrs = {
        'session.id': state.id, 'interview.request_id': request_id,
        'interview.attempt': attempt,
        'interview.context.messages': len(request.messages),
        'interview.context.messages_chars': _size(request.messages),
        'interview.context.tools_chars': _size(request.parameters.get('tools', [])),
        'interview.context.plan_chars': _size(state.plan),
        'interview.context.examination_chars': _size(state.examination),
    }
    for role in ('system', 'user', 'assistant', 'tool'):
        attrs[f'interview.context.{role}_chars'] = sum(
            _size(m) for m in request.messages if m.get('role') == role)
    attrs['interview.context.reasoning_chars'] = sum(
        len(m.get('reasoning_content') or '') for m in request.messages)
    return attrs


def update_attributes(state, update, call_id: str, before: dict) -> dict:
    """用更新前的考察记录和当前状态生成变更属性。"""
    old_questions = before.get('questions', [])
    questions = state.examination.get('questions', [])
    old = old_questions[-1] if old_questions else {}
    current = questions[-1] if questions else {}
    target_id = update.main_question_id if update.status == 'maintain_state' else old.get('id')
    previous_target = next((q for q in old_questions if q['id'] == target_id), {})
    revised_old = next((q for q in questions if q['id'] == target_id), {})
    old_pending = set(previous_target.get('pending_points', []))
    new_pending = set(revised_old.get('pending_points', []))
    assessment = update.patch.assessment if update.status == 'maintain_state' else None
    attrs = {
        'session.id': state.id, 'interview.action': update.status,
        'interview.tool_call_id': call_id,
        'interview.previous_main_question_id': old.get('id', ''),
        'interview.main_question_id': current.get('id', ''),
        'interview.message_id': state.messages[-1]['id'] if update.status != 'maintain_state' else '',
        'interview.target_main_question_id': target_id or '',
        'interview.pending.before_count': len(old_pending),
        'interview.pending.current_count': len(current.get('pending_points', [])),
        'interview.pending.previous_added_count': len(new_pending - old_pending),
        'interview.pending.previous_removed_count': len(old_pending - new_pending),
        'interview.assessment.submitted': update.status == 'maintain_state' and
                                          'assessment' in update.patch.model_fields_set,
        'interview.state.before_hash': _state_hash(before),
        'interview.state.after_hash': _state_hash(state.examination),
    }
    if assessment:
        attrs['interview.assessment.main_question_id'] = target_id or ''
        attrs['interview.assessment.result'] = assessment.result
        attrs['interview.assessment.source_message_ids'] = assessment.source_message_ids
    latest_answer = next((m for m in reversed(state.messages) if m['role'] == 'user'), None)
    if latest_answer:
        attrs['interview.answer_message_id'] = latest_answer['id']
    if update.status == 'end':
        attrs['interview.end_reason'] = update.extra.reason
    return attrs


def _state_hash(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def record_update_applied(attributes: dict, request_id: str) -> None:
    # Called only after store.write. This confirms runtime publication, not UI delivery
    # or the final end-of-session database transaction.
    with span('interview.update_applied', 'TOOL', {
        **attributes, 'interview.request_id': request_id, 'interview.applied': True,
        'interview.publication': 'runtime_store',
    }):
        pass


def record_update_discarded(session_id: str, request_id: str, reply, reason: str) -> None:
    if reply is None:
        return
    update, call_id = reply
    with span('interview.update_discarded', 'TOOL', {
        'session.id': session_id, 'interview.request_id': request_id,
        'interview.action': update.status, 'interview.tool_call_id': call_id,
        'interview.applied': False, 'interview.discard_reason': reason,
    }):
        pass
