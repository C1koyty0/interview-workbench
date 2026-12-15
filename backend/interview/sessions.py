"""管理单进程文字面试。创建并准备首问后进入会话，每次提交回答后按调度标志生成下一轮。"""

import copy
import json
import logging
import secrets
import uuid
import time
from datetime import datetime, timedelta, timezone
from threading import Event, Thread

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from backend.prompts.loader import load_prompt
from backend.tracing import traced
from backend.interview.telemetry import update_attributes, record_update_applied, record_update_discarded
from backend.db import SessionLocal
from backend.interview.context import FullHistoryContextBuilder
from backend.interview.planner_agent import MAX_CALLS
from backend.interview.plans import process_plan, reserve_plan, source_snapshot, validate_plan
from backend.interview.reviews import dispatch_reviews, frozen_review, public_review, retry_review
from backend.interview.tool_loop import ReplyOutputError, run_tools
from backend.interview.state import ActiveInterview, InterviewStateStore, MemoryInterviewStateStore
from backend.llm.transport import ChatRequest, LLMError, complete
from backend.models import InterviewPlan, InterviewSession, ResumeVersion
from backend.llm.structured_output import configured_llm


router = APIRouter(prefix="/api/interviews", tags=["interviews"])
logger = logging.getLogger("interview_workbench")
store: InterviewStateStore = MemoryInterviewStateStore()
context_builder = FullHistoryContextBuilder()
_stop = Event()
_worker: Thread | None = None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def session_out(item: InterviewSession, state: ActiveInterview | None = None) -> dict:
    """生成公开会话详情，传入活动状态时优先展示实时进度。"""
    def timestamp(value):
        return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value

    examination = copy.deepcopy(item.examination) if item.status == "ended" else None
    for question in (examination or {}).get('questions', []):
        question.pop('knowledge_ids', None)
    return {
        "id": item.id, "resume_id": item.resume_id, "status": state.phase if state else item.status,
        "error": state.error if state else item.error, "started_at": timestamp(item.started_at),
        "deadline_at": timestamp(item.deadline_at), "ended_at": timestamp(item.ended_at), "end_reason": item.end_reason,
        "rounds": 1 + sum(m['role'] == 'user' for m in state.messages) if state and state.started_at else item.rounds,
        "messages": state.messages if state else (item.transcript or []),
        "inflight": bool(state.inflight) if state else False,
        "examination": examination,
        "review_status": item.review_status, "review_reason": item.review_reason,
        "review": public_review(item.review), "server_now": utcnow(),
    }


def authorized(session_id: str, token: str | None) -> ActiveInterview:
    """校验会话令牌并返回活动状态副本。"""
    state = store.read(session_id)
    if state is None:
        raise HTTPException(409, "活动面试不可恢复，请查看结束记录或重新开始")
    if not token or not secrets.compare_digest(token, state.access_token):
        raise HTTPException(403, "当前页面没有本场面试的访问凭据")
    return state


def create_interview(resume_id: int, request_id: str) -> tuple[dict, bool]:
    """按 request_id 去重，返回会话信息和是否需要后台调用 prepare_interview。"""
    with store.transaction():
        with SessionLocal.begin() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            old = db.scalar(select(InterviewSession).where(InterviewSession.request_id == request_id))
            if old:
                state = store.read(old.id)
                result = session_out(old, state)
                # Request replay only; no browser storage or session-discovery endpoint.
                if state:
                    result['access_token'] = state.access_token
                return result, False
            resume = db.get(ResumeVersion, resume_id)
            if resume is None:
                raise HTTPException(404, "简历版本不存在")
            try:
                source_snapshot(resume)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            current = db.scalar(select(InterviewSession).where(
                InterviewSession.status.in_(['preparing', 'ready', 'active', 'ending']),
            ))
            if current:
                raise HTTPException(409, "已有面试正在进行或等待结束，请在原页面完成本场面试")
            session_id = str(uuid.uuid4())
            item = InterviewSession(id=session_id, resume_id=resume_id, request_id=request_id, status='preparing')
            db.add(item)
            db.flush()
            result = session_out(item)
        state = ActiveInterview(id=session_id, access_token=secrets.token_urlsafe(32))
        store.create(state)
        result['access_token'] = state.access_token
        return result, True


# 获取或生成计划并准备首问，等待用户进入后再计时。
@traced('prepare_interview')
def prepare_interview(session_id: str) -> None:
    with store.transaction():
        state = store.read(session_id)
        if state is None or state.phase != 'preparing' or state.inflight:
            return
        state.inflight = 'opening'
        store.write(state)
    try:
        with SessionLocal() as db:
            record = db.get(InterviewSession, session_id)
            resume_id = record.resume_id
        plan_status, _, schedule = reserve_plan(resume_id, 'session_' + session_id.replace('-', ''))
        if schedule or plan_status['status'] == 'queued':
            process_plan(plan_status['id'])
        with SessionLocal() as db:
            pending = db.get(InterviewPlan, plan_status['id'])
            generation = pending.generation_config
            attempts = 4 if pending.steps is not None else 1
            if pending.steps and 'selection' in pending.steps:
                attempts += MAX_CALLS
            wait_budget = attempts * (generation['timeout'] * (generation['network_retries'] + 1) + 15)
        waiting_until = time.monotonic() + max(125, wait_budget)
        while True:
            with SessionLocal() as db:
                plan = db.get(InterviewPlan, plan_status['id'])
                if plan.status == 'complete':
                    state.plan = validate_plan(plan.plan, plan.source_snapshot)
                    state.source = {k: v for k, v in plan.source_snapshot.items() if k != 'planning'}
                    plan_id = plan.id
                    break
                if plan.status not in {'queued', 'running'} or time.monotonic() >= waiting_until:
                    raise ValueError('plan_unavailable')
            if not store.read(session_id):
                return
            time.sleep(0.1)
        state.turn_prompt = load_prompt('interview-agent-tools-turn').model_dump(mode='json')
        request = context_builder.build(state, utcnow())
        reply = request_reply(request, session_id, 'opening', state)
        with store.transaction():
            current = store.read(session_id)
            if current is None or current.phase != 'preparing':
                record_update_discarded(session_id, 'opening', reply, 'preparation_stopped')
                return
            applied = commit_reply(state, reply)
            state.phase, state.inflight, state.error = 'ready', None, None
            with SessionLocal.begin() as db:
                item = db.get(InterviewSession, session_id)
                item.plan_id, item.status = plan_id, 'ready'
                item.prompt_snapshots = {'turn': state.turn_prompt}
            store.write(state)
            record_update_applied(applied, 'opening')
    except Exception as exc:
        log_reply_failure(session_id, 'opening', exc)
        with store.transaction():
            state = store.read(session_id)
            if state and state.phase == 'preparing':
                with SessionLocal.begin() as db:
                    item = db.get(InterviewSession, session_id)
                    item.status, item.error = 'failed', '面试准备失败，请检查分析和模型设置后重新开始'
                    item.review_status, item.review_reason = 'skipped', 'not_started'
                store.delete(session_id)


def commit_reply(state, reply):
    """应用工具操作并把结果追加到协议历史，返回追踪属性。"""
    update, call_id = reply.arguments, reply.id
    before = state.examination
    result = reply.execute(state, message)
    state.protocol.append({'role': 'tool', 'tool_call_id': call_id,
                           'content': json.dumps(result, ensure_ascii=False)})
    return update_attributes(state, update, call_id, before)


# 为当前请求绑定状态检查和发布回调，驱动面试工具循环。
@traced('request_reply')
def request_reply(request: ChatRequest, session_id: str, request_id: str, state: ActiveInterview):
    from backend.interview.model import turn_parameters

    config = configured_llm()
    request = ChatRequest(request.messages, {**request.parameters, **turn_parameters(config)}, request.prompt_refs)

    def current():
        value = store.read(session_id)
        expected_phase = 'preparing' if request_id == 'opening' else 'active'
        if (not value or value.phase != expected_phase or value.ending_reason
                or value.inflight != request_id
                or (value.deadline_at and utcnow() >= value.deadline_at)):
            raise ReplyOutputError('面试已停止，本次操作未生效')
        return value

    def publish(reply):
        with store.transaction():
            value = current()
            value.protocol = copy.deepcopy(state.protocol)
            applied = commit_reply(value, reply)
            store.write(value)
            record_update_applied(applied, request_id)
            state.examination = value.examination
            state.protocol = value.protocol

    return run_tools(request, state, request_id, config=config, complete=complete, current=current,
                     publish=publish, make_message=message, now=utcnow, log_failure=log_reply_failure)


def log_reply_failure(session_id: str, request_id: str, exc: Exception, response=None) -> str:
    # Never log response text, candidate input, credentials or exception messages.
    if isinstance(exc, LLMError):
        category = exc.category
        detail = {'timeout': '模型请求超时', 'network': '模型网络连接失败',
                  'authentication': '模型认证失败', 'rate_limit': '模型请求受限'}.get(category, '模型通信失败')
    elif response is not None:
        if response.finish_reason == 'length':
            category, detail = 'output_truncated', '模型输出达到长度上限'
        elif response.finish_reason == 'content_filter' or response.message.get('refusal'):
            category, detail = 'refusal', '模型拒绝回复'
        elif not isinstance(response.content, str) or not response.content.strip():
            category, detail = 'empty_output', '模型返回空白内容'
        else:
            category, detail = 'invalid_output', '模型未返回有效的回复 JSON'
    else:
        category, detail = 'internal_error', '回复处理失败'
    logger.warning(
        'Interview reply failed session_id=%s request_id=%s category=%s exception_type=%s '
        'http_status=%s finish_reason=%s content_chars=%s completion_tokens=%s',
        session_id, request_id, category, type(exc).__name__,
        exc.status_code if isinstance(exc, LLMError) else None,
        response.finish_reason if response else None,
        len(response.content) if response and isinstance(response.content, str) else None,
        response.usage.get('completion_tokens') if response else None,
    )
    return detail

def message(role: str, content: str, request_id: str | None = None, *, finished: bool = False) -> dict:
    """构造对话消息，使用 request_id 关联本轮提交。"""
    result = {'id': str(uuid.uuid4()), 'role': role, 'content': content, 'created_at': utcnow().isoformat()}
    if role == 'assistant':
        result['question_id'] = result['id']
        result['finished'] = finished
    if request_id:
        result['request_id'] = request_id
    return result


def enter_interview(session_id: str, token: str | None) -> dict:
    """首问就绪后开始计时，重复进入不会重置截止时间。"""
    if authorized(session_id, token).phase == 'active':
        return get_active(session_id, token)
    with store.transaction():
        state = authorized(session_id, token)
        if state.phase == 'active':
            with SessionLocal() as db:
                return session_out(db.get(InterviewSession, session_id), state)
        if state.phase != 'ready':
            raise HTTPException(409, "首问尚未准备完成")
        now = utcnow()
        state.started_at, state.deadline_at = now, now + timedelta(minutes=90)
        state.phase = 'active'
        with SessionLocal.begin() as db:
            item = db.get(InterviewSession, session_id)
            item.status, item.started_at, item.deadline_at = 'active', state.started_at, state.deadline_at
            result = session_out(item, state)
        store.write(state)
        return result


def get_active(session_id: str, token: str | None) -> dict:
    state = store.read(session_id)
    if state:
        state = authorized(session_id, token)
        if state.phase == 'active' and state.deadline_at and utcnow() >= state.deadline_at:
            finish_interview(session_id, 'time_limit')
            state = store.read(session_id)
    with SessionLocal() as db:
        item = db.get(InterviewSession, session_id)
        if item is None:
            raise HTTPException(404, "面试记录不存在")
        return session_out(item, state)


def submit_answer(session_id: str, token: str | None, request_id: str, text: str) -> tuple[dict, bool]:
    """使用相同 request_id 重试同一次提交，返回会话信息和是否需要调用 generate_turn。"""
    text = text.strip()
    if not text or len(text) > 12000:
        raise HTTPException(422, "回答需要1–12,000个字符")
    expired = False
    with store.transaction():
        state = authorized(session_id, token)
        if state.phase != 'active' or state.ending_reason:
            raise HTTPException(409, "面试已停止接收回答")
        if utcnow() >= state.deadline_at:
            expired = True
        else:
            previous = state.requests.get(request_id)
            if previous:
                if previous['text'] != text:
                    raise HTTPException(409, "重复请求的回答内容不一致")
                if previous['status'] in {'pending', 'complete'}:
                    with SessionLocal() as db:
                        return session_out(db.get(InterviewSession, session_id), state), False
            elif state.inflight or (state.requests and list(state.requests.values())[-1]['status'] == 'failed'):
                raise HTTPException(409, "请等待面试官回复，或重试上一次回答")
            if state.inflight:
                raise HTTPException(409, "面试官正在回复")
            if not previous:
                item = message('user', text, request_id)
                questions = state.examination.get('questions', [])
                item['main_question_id'] = questions[-1]['id'] if questions else None
                state.messages.append(item)
            state.requests[request_id] = {'text': text, 'status': 'pending'}
            state.inflight, state.error = request_id, None
            store.write(state)
            with SessionLocal() as db:
                result = session_out(db.get(InterviewSession, session_id), state)
    if expired:
        finish_interview(session_id, 'time_limit')
        raise HTTPException(409, "面试已达到90分钟上限")
    return result, True


# 后台生成本轮回复，发布前检查请求是否仍然有效。
@traced('generate_turn')
def generate_turn(session_id: str, request_id: str) -> None:
    with store.transaction():
        state = store.read(session_id)
        if not state or state.phase != 'active' or state.inflight != request_id:
            return
        if state.requests[request_id].get('claimed'):
            return
        state.requests[request_id]['claimed'] = True
        store.write(state)
    response = None
    reply = None
    try:
        reply = request_reply(context_builder.build(state, utcnow()), session_id, request_id, state)
        error = None
    except Exception as exc:
        detail = (exc.detail if isinstance(exc, ReplyOutputError)
                  else log_reply_failure(session_id, request_id, exc, response))
        error = ('对话已达到上下文预算，请结束并保存本场面试'
                 if isinstance(exc, ValueError) and str(exc) == 'context_budget'
                 else f'面试官回复失败（{detail}），回答已保留，请重试本次回答或结束面试')
    finish_reason = None
    with store.transaction():
        current = store.read(session_id)
        if not current or current.phase != 'active' or current.inflight != request_id or current.ending_reason:
            record_update_discarded(session_id, request_id, reply, 'turn_stopped_or_replaced')
            return
        if utcnow() >= current.deadline_at:
            record_update_discarded(session_id, request_id, reply, 'deadline_reached')
            finish_reason = 'time_limit'
        else:
            current.inflight = None
            current.protocol = state.protocol
            if error:
                current.requests[request_id].update(status='failed', claimed=False)
                current.error = error
                store.write(current)
                return
            applied = commit_reply(current, reply)
            current.requests[request_id]['status'] = 'complete'
            current.error = None
            store.write(current)
            record_update_applied(applied, request_id)
            if reply.arguments.status == 'end':
                finish_reason = 'user_ended' if reply.arguments.extra.reason == 'user_requested' else 'completed'
                current.phase, current.ending_reason = 'ending', finish_reason
                store.write(current)
    if finish_reason:
        finish_interview(session_id, finish_reason)


# 保存结束快照后移除活动状态。保存失败时保留对话以便重试。
@traced('finish_interview')
def finish_interview(session_id: str, reason: str = 'user_ended') -> dict:
    with store.transaction():
        state = store.read(session_id)
        if not state:
            with SessionLocal() as db:
                item = db.get(InterviewSession, session_id)
                if item is None:
                    raise HTTPException(404, "面试记录不存在")
                return session_out(item)
        state.ending_reason = state.ending_reason or reason
        state.phase, state.inflight = 'ending', None
        store.write(state)
        rounds = 1 + sum(m['role'] == 'user' for m in state.messages) if state.started_at else 0
    # Freeze Registry templates after stopping input, without a DB transaction or state lock.
    prompts = dict(state.review_prompts or {})
    errors = {}
    if rounds >= 3:
        for name, prompt_name in [('assessment', 'interview-review-summary'), ('questions', 'interview-main-question-review'),
                                  ('eligibility', 'interview-review-eligibility')]:
            if name not in prompts:
                try:
                    prompts[name] = load_prompt(prompt_name).model_dump(mode='json')
                except Exception:
                    errors[name] = '点评提示词加载失败，请检查 Phoenix 后重试'
    if 'eligibility' in errors:
        errors.update({name: errors['eligibility'] for name in ('assessment', 'questions')})
    with store.transaction():
        current = store.read(session_id)
        if current is None:
            with SessionLocal() as db:
                return session_out(db.get(InterviewSession, session_id))
        # A concurrent end may have bound a snapshot already; never replace that version.
        current.review_prompts = {**prompts, **(current.review_prompts or {})}
        prompts = current.review_prompts
        errors = {key: value for key, value in errors.items() if key not in prompts}
        store.write(current)
        try:
            with SessionLocal.begin() as db:
                item = db.get(InterviewSession, session_id)
                item.status, item.end_reason, item.ended_at = 'ended', current.ending_reason, utcnow()
                item.transcript, item.rounds, item.error = current.messages, rounds, None
                item.examination, item.model_protocol = current.examination, current.protocol
                item.review_status = ('failed' if all(name in errors for name in ('assessment', 'questions')) else 'queued') if rounds >= 3 else 'skipped'
                item.review_reason = ('prompt_unavailable' if all(name in errors for name in ('assessment', 'questions')) else None) if rounds >= 3 else 'insufficient_rounds'
                item.review = frozen_review(current.plan, current.messages, {
                    'rounds': rounds, 'end_reason': current.ending_reason,
                    'examination': current.examination,
                    'started_at': current.started_at.isoformat() if current.started_at else None,
                    'ended_at': item.ended_at.isoformat(),
                }, prompts=prompts, errors=errors) if rounds >= 3 else None
                item.prompt_snapshots = {'turn': current.turn_prompt, 'review': prompts}
                result = session_out(item)
        except Exception:
            current.error = '结束结果保存失败，对话仍保留在服务端，请重试结束'
            store.write(current)
            raise HTTPException(503, current.error) from None
        store.delete(session_id)
        return result


def interrupt_interviews(db) -> None:
    """重启时结束失去内存状态的会话，并标记中断的点评任务。"""
    for item in db.scalars(select(InterviewSession).where(InterviewSession.status.in_(['preparing', 'ready', 'active', 'ending']))):
        item.status, item.end_reason, item.ended_at = 'ended', 'server_restart', utcnow()
        item.review_status, item.review_reason = 'skipped', 'transcript_unavailable'
        item.error = None
    for item in db.scalars(select(InterviewSession).where(InterviewSession.review_status.in_(['queued', 'running']))):
        item.review_status, item.review_reason = 'failed', 'server_restart'
        if item.review:
            review = copy.deepcopy(item.review)
            for task in review.get('tasks', {}).values():
                if task['status'] in {'queued', 'running'}:
                    task.update(status='failed', error='服务重启，请重试点评')
            item.review = review


def sweep_interviews() -> None:
    """定期检查活动会话并处理已到期的面试。"""
    for session_id in store.ids():
        state = store.read(session_id)
        if not state:
            continue
        if state.ending_reason or (state.deadline_at and utcnow() >= state.deadline_at):
            try:
                finish_interview(session_id, state.ending_reason or 'time_limit')
            except Exception:
                pass  # Retain state and retry persistence on the next sweep.


def start_interview_worker() -> None:
    global _worker
    _stop.clear()
    def run():
        while not _stop.wait(0.25):
            sweep_interviews()
            try:
                dispatch_reviews()
            except Exception:
                pass  # Keep deadline handling available if review storage is unavailable.
    _worker = Thread(target=run, daemon=True, name='interview-deadlines')
    _worker.start()


def stop_interview_worker() -> None:
    _stop.set()
    if _worker:
        _worker.join(timeout=2)


class StartInput(BaseModel):
    resume_id: int = Field(gt=0)
    request_id: str = Field(min_length=1, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')


class AnswerInput(BaseModel):
    request_id: str = Field(min_length=1, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')
    text: str = Field(min_length=1, max_length=12000)

@router.post('', status_code=202)
def start(data: StartInput, background: BackgroundTasks):
    result, schedule = create_interview(data.resume_id, data.request_id)
    if schedule:
        background.add_task(prepare_interview, result['id'])
    return result

@router.get('')
def history(offset: int = 0, limit: int = 20):
    if offset < 0 or not 1 <= limit <= 100:
        raise HTTPException(422, '分页参数无效')
    with SessionLocal() as db:
        items = db.scalars(select(InterviewSession).where(InterviewSession.status == 'ended')
                           .order_by(InterviewSession.ended_at.desc(), InterviewSession.id.desc())
                           .offset(offset).limit(limit + 1)).all()
        return {'items': [{key: value for key, value in session_out(item).items()
                           if key not in {'messages', 'review'}} for item in items[:limit]],
                'has_more': len(items) > limit}


@router.post('/{session_id}/review/retry', status_code=202)
def retry(session_id: str):
    retry_review(session_id)
    return get_active(session_id, None)


@router.get('/{session_id}')
def status(session_id: str, x_interview_token: str | None = Header(default=None)):
    return get_active(session_id, x_interview_token)

@router.post('/{session_id}/enter')
def enter(session_id: str, x_interview_token: str | None = Header(default=None)):
    return enter_interview(session_id, x_interview_token)

@router.post('/{session_id}/answers', status_code=202)
def answer(session_id: str, data: AnswerInput, background: BackgroundTasks,
           x_interview_token: str | None = Header(default=None)):
    result, schedule = submit_answer(session_id, x_interview_token, data.request_id, data.text)
    if schedule:
        background.add_task(generate_turn, session_id, data.request_id)
    return result

@router.post('/{session_id}/end')
def end(session_id: str, x_interview_token: str | None = Header(default=None)):
    if store.read(session_id):
        authorized(session_id, x_interview_token)
    return finish_interview(session_id)
