"""管理内部面试计划。先调用 reserve_plan，根据调度标志决定是否后台执行 process_plan。"""

import copy
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from backend.digests import json_digest
from backend.prompts.loader import load_prompt, published
from backend.prompts.contracts import PromptError, PromptSnapshot
from backend.tracing import traced, span, current_trace_ids, mark_failure
from backend.db import SessionLocal
from backend.llm.diagnostics import record_failure
from backend.llm.transport import ChatRequest, LLMConfig, LLMError, complete
from backend.models import InterviewPlan, InterviewPlanRequest, ResumeVersion
from backend.resumes import validated_deep_dive
from backend.config import settings
from backend.interview import planning_sources
from backend.interview.plan_steps import (
    material_contract, sourced_questions,
    STEP_PROMPTS, questions_input, validate_questions, validate_criteria, criteria_input, assemble_plan, response_format, schema_instruction,
)
from backend.llm.structured_output import configured_llm, parse_json_object


router = APIRouter(prefix="/api/interview-plans", tags=["interview-plans"])
logger = logging.getLogger('interview_workbench')
SCHEMA_VERSION = 1
PROMPT_ID = "resume-interview-plan"
PROMPT_VERSION = "2"
MAX_TOKENS = 8000
PLAN_SYSTEM = published(PROMPT_ID).messages[0].content

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class PlanDimension(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    dimension: NonEmpty
    scoring_criteria: NonEmpty


class PlanQuestion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    content: NonEmpty
    dimension: NonEmpty
    source_point_refs: list[NonEmpty]
    knowledge_ids: list[NonEmpty] = Field(default_factory=list, max_length=6)


class PlanContent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    dimensions: list[PlanDimension] = Field(min_length=1)
    questions: list[PlanQuestion] = Field(min_length=4, max_length=8)


def digest(value: dict) -> str:
    return json_digest(value, compact=True)


def source_snapshot(resume: ResumeVersion) -> tuple[dict, str]:
    """冻结简历和深挖结果，返回快照及用于识别输入变化的摘要值。"""
    deep_dive = validated_deep_dive(resume)
    snapshot = {
        "resume_id": resume.id, "content_hash": resume.content_hash, "content": resume.content,
        "analysis_schema_version": resume.analysis_schema_version,
        "analysis_hash": digest(deep_dive), "summary": deep_dive["summary"],
        "points": [{"id": f"point_{index + 1}", **point} for index, point in enumerate(deep_dive["points"])],
    }
    return snapshot, digest(snapshot)


def validate_plan(data: dict, snapshot: dict) -> dict:
    """根据来源快照核验最终计划的维度、题目和深挖点引用。"""
    plan = PlanContent.model_validate(data)
    dimensions = [item.dimension for item in plan.dimensions]
    if len(dimensions) != len(set(dimensions)):
        raise ValueError("Duplicate dimensions")
    refs = {point["id"] for point in snapshot["points"]}
    for question in plan.questions:
        if question.dimension not in dimensions:
            raise ValueError("Unknown dimension")
        if len(question.source_point_refs) != len(set(question.source_point_refs)) or not set(question.source_point_refs) <= refs:
            raise ValueError("Invalid source references")
        if question.knowledge_ids:
            allowed = snapshot.get('planning', {}).get('knowledge_ids', [])
            if len(set(question.knowledge_ids)) != len(question.knowledge_ids) or not set(question.knowledge_ids) <= set(allowed):
                raise ValueError('Invalid knowledge references')
    return plan.model_dump(exclude_defaults=True)


def plan_out(plan: InterviewPlan) -> dict:
    """只返回计划状态等公开信息，隐藏题目与评分标准。"""
    return {key: getattr(plan, key) for key in (
        "id", "resume_id", "status", "error", "created_at", "completed_at",
    )}


def valid_plan(db: Session, resume_id: int, content_hash: str) -> InterviewPlan | None:
    candidates = db.scalars(select(InterviewPlan).where(
        InterviewPlan.resume_id == resume_id,
        InterviewPlan.status == "complete", InterviewPlan.schema_version == SCHEMA_VERSION,
    ).order_by(InterviewPlan.id.desc()))
    current = planning_sources.freeze(db, persist=False) if settings.planner_agent_enabled else None
    for item in candidates:
        try:
            if item.source_snapshot.get('planning') != current:
                continue
            if item.source_snapshot['content_hash'] != content_hash:
                continue
            validate_plan(item.plan, item.source_snapshot)
            return item
        except (ValidationError, ValueError, TypeError, KeyError):
            continue
    return None


def _reserve_plan(resume_id: int, request_id: str, *, force: bool = False, templates: dict[str, PromptSnapshot] | None = None) -> tuple[dict, bool, bool] | None:
    """Return status, reused, should_schedule; future session starts use force=False."""
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        resume = db.get(ResumeVersion, resume_id)
        if resume is None:
            raise HTTPException(404, "简历版本不存在")
        # A replay identifies the original operation even if the analysis has since changed.
        replay = db.get(InterviewPlanRequest, (resume_id, request_id))
        if replay:
            return plan_out(db.get(InterviewPlan, replay.plan_id)), True, False

        def bind_request(item: InterviewPlan, reused: bool, schedule: bool) -> tuple[dict, bool, bool]:
            db.add(InterviewPlanRequest(resume_id=resume_id, request_id=request_id, plan_id=item.id))
            return plan_out(item), reused, schedule

        try:
            snapshot, source_hash = source_snapshot(resume)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if not force:
            previous = valid_plan(db, resume_id, resume.content_hash)
            if previous:
                return bind_request(previous, True, False)
        pending = db.scalar(select(InterviewPlan).where(
            InterviewPlan.resume_id == resume_id,
            InterviewPlan.status.in_(["queued", "running"]),
        ))
        if pending:
            return bind_request(pending, True, False)
        if templates is None:
            return None
        config = configured_llm()
        template = templates['questions']
        rendered = template.render({'snapshot': json.dumps(questions_input(snapshot), ensure_ascii=False, sort_keys=True)})
        prompt = {"system": rendered[0]['content'], "user": rendered[1]['content'],
                  "template": template.model_dump(mode='json'),
                  "steps": {name: value.model_dump(mode='json') for name, value in templates.items()},
                  "schemas": {name: schema_instruction(name) for name in STEP_PROMPTS},
                  "response_formats": {name: response_format(name, settings.interview_plan_output_mode)
                                       for name in STEP_PROMPTS}}
        tasks = {name: {"status": "queued", "result": None, "attempts": []} for name in STEP_PROMPTS}
        if settings.planner_agent_enabled:
            snapshot['planning'] = planning_sources.freeze(db, persist=True)
            source_hash = digest(snapshot)
            material_contract(prompt)
            tasks['selection'] = {'status': 'queued', 'result': None, 'attempts': []}
        item = InterviewPlan(
            resume_id=resume_id, request_id=request_id, source_hash=source_hash, source_snapshot=snapshot,
            schema_version=SCHEMA_VERSION, status="queued", model=config.model,
            generation_config={"endpoint": config.endpoint, "model": config.model, "timeout": config.timeout,
                               "network_retries": config.network_retries, "max_tokens": 4096, "temperature": 0.2,
                               "output_mode": settings.interview_plan_output_mode, "content_references": "names"},
            steps=tasks,
            prompt_id=STEP_PROMPTS["questions"], prompt_version=template.version, prompt_snapshot=prompt, prompt_hash=digest(prompt),
        )
        db.add(item)
        db.flush()
        return bind_request(item, False, True)


def reserve_plan(resume_id: int, request_id: str, *, force: bool = False) -> tuple[dict, bool, bool]:
    """返回计划状态、是否复用、是否需要调度。相同 request_id 用于重放同一次请求。"""
    result = _reserve_plan(resume_id, request_id, force=force)
    if result is not None:
        return result
    templates = {name: load_prompt(prompt_id) for name, prompt_id in STEP_PROMPTS.items()}
    return _reserve_plan(resume_id, request_id, force=force, templates=templates)


def save_steps(plan_id: int, steps: dict) -> None:
    """仅向运行中的计划写入阶段进度，避免迟到的结果覆盖终态。"""
    with SessionLocal.begin() as db:
        item = db.get(InterviewPlan, plan_id)
        if item.status != 'running':
            raise RuntimeError('plan_not_running')
        item.steps = copy.deepcopy(steps)


def validation_feedback(exc: Exception) -> str:
    """将校验异常整理成供模型修正输出的简短反馈。"""
    if isinstance(exc, ValidationError):
        issues = [{'field': list(row['loc']), 'type': row['type']} for row in exc.errors()]
        return json.dumps(issues[:12], ensure_ascii=False)
    if isinstance(exc, json.JSONDecodeError):
        return 'invalid_json'
    return str(exc) if str(exc) in {
        'duplicate_dimensions', 'dimension_coverage', 'source_references', 'duplicate_questions',
        'knowledge_references', 'criteria_coverage', 'truncated', 'empty_response',
    } else 'invalid_output'


def failure_kind(exc: Exception) -> str:
    if isinstance(exc, LLMError):
        return 'transport'
    if isinstance(exc, json.JSONDecodeError):
        return 'json_syntax'
    if isinstance(exc, ValidationError):
        return 'schema'
    if str(exc) in {'truncated', 'refusal', 'empty_response'}:
        return str(exc)
    return 'references' if isinstance(exc, ValueError) else 'unexpected'


def run_step(plan_id: int, name: str, payload: dict, prompt: dict, generation: dict,
             config: LLMConfig, steps: dict, validator: Callable[[dict], dict]) -> dict:
    """执行单个生成阶段，校验模型输出并记录尝试结果。"""
    task = steps[name]
    template = PromptSnapshot.model_validate(prompt['steps'][name])
    if 'messages' not in task:
        task['messages'] = template.render({'snapshot': json.dumps(payload, ensure_ascii=False, sort_keys=True)})
        task['messages'][0]['content'] += prompt['schemas'][name]
    base_messages = task['messages']
    feedback = None
    max_tokens = generation['max_tokens']
    # One regeneration for syntax/schema/reference failures; transport retries stay in complete().
    for retry in range(2):
        task['status'], task['error'] = 'running', None
        attempt = {'status': 'running', 'attempt': len(task['attempts']) + 1,
                   'started_at': datetime.now(timezone.utc).isoformat(), 'max_tokens': max_tokens}
        task['attempts'].append(attempt)
        messages = copy.deepcopy(base_messages)
        if feedback:
            messages.append({'role': 'user', 'content': '上次输出未通过校验，请按原始输入重新生成完整JSON。错误：' + feedback})
        request = ChatRequest(messages, {
            'max_tokens': max_tokens, 'temperature': generation['temperature'],
            'response_format': prompt['response_formats'][name],
        }, (template.reference(),))
        response = None
        terminal = False
        with span('interview.plan.' + name, attributes={
            'interview.plan_id': plan_id, 'plan.step': name, 'plan.attempt': attempt['attempt'],
        }):
            attempt.update(current_trace_ids())
            save_steps(plan_id, steps)
            started = time.monotonic()
            try:
                response = complete(config, request)
                attempt.update(model=response.model, finish_reason=response.finish_reason,
                               usage=response.usage, request_id=response.request_id)
                if response.message.get('refusal') or response.finish_reason == 'content_filter':
                    terminal = True
                    raise ValueError('refusal')
                if response.finish_reason == 'length':
                    raise ValueError('truncated')
                if not isinstance(response.content, str) or not response.content.strip():
                    raise ValueError('empty_response')
                result = validator(parse_json_object(response.content))
            except Exception as exc:
                attempt.update(status='failed', error=validation_feedback(exc), failure_kind=failure_kind(exc))
                task['status'], task['error'] = 'failed', '步骤输出格式或来源校验失败，请重试'
                record_failure(stage='interview.plan.' + name, request=request, response=response, error=exc,
                               model=config.model, secrets=(config.api_key,),
                               context={'plan_id': plan_id, 'step': name, **attempt})
                if terminal or retry or not isinstance(exc, (ValueError, TypeError)):
                    raise
                feedback = validation_feedback(exc)
                if response is not None and response.finish_reason == 'length':
                    max_tokens = min(max_tokens * 2, 16000)
            else:
                attempt['status'] = 'complete'
                task.update(status='complete', result=result, error=None)
                return result
            finally:
                attempt['duration_ms'] = round((time.monotonic() - started) * 1000)
                attempt['completed_at'] = datetime.now(timezone.utc).isoformat()
                save_steps(plan_id, steps)
    raise AssertionError('unreachable')


def select_for_plan(plan_id: int, config: LLMConfig, resume: dict, frozen: dict, steps: dict) -> dict:
    task = steps['selection']
    if task['status'] == 'complete':
        return task['result']
    attempt = {'status': 'running', 'started_at': datetime.now(timezone.utc).isoformat()}
    task['attempts'].append(attempt)
    task['status'] = 'running'
    save_steps(plan_id, steps)
    started = time.monotonic()
    try:
        with span('interview.plan.selection', attributes={'interview.plan_id': plan_id}):
            result = planning_sources.select(config, resume, frozen)
        task.update(status='complete', result=result)
        attempt.update(status='complete', usage=result.get('metrics'))
        return result
    except Exception:
        task.update(status='failed', error='selection_failed')
        attempt['status'] = 'failed'
        raise
    finally:
        attempt.update(duration_ms=round((time.monotonic() - started) * 1000),
                       completed_at=datetime.now(timezone.utc).isoformat())
        save_steps(plan_id, steps)


def process_steps(plan_id: int, snapshot: dict, prompt: dict, generation: dict, steps: dict) -> None:
    """复用已完成的阶段，按出题、生成评分标准的顺序组装计划。"""
    result = None
    error = None
    try:
        config = replace(configured_llm(), endpoint=generation['endpoint'], model=generation['model'],
                         timeout=generation['timeout'], network_retries=generation['network_retries'])
        if generation.get('content_references') == 'names':
            question_payload = questions_input(snapshot)
            question_validator, criteria_validator = validate_questions, validate_criteria
            criteria_payload, assembler = criteria_input, assemble_plan
        else:
            from backend.interview import plan_steps_legacy as legacy
            question_payload = snapshot
            question_validator, criteria_validator = legacy.validate_questions, legacy.validate_criteria
            criteria_payload, assembler = legacy.criteria_input, legacy.assemble_plan
        selection = None
        if 'selection' in steps:
            selection = select_for_plan(plan_id, config, question_payload, snapshot['planning'], steps)
            question_payload.update(planning_sources.material_input(selection))
            def question_validator(value, source):
                return sourced_questions(value, source, selection['knowledge'])
        questions = steps['questions']['result'] if steps['questions']['status'] == 'complete' else run_step(
            plan_id, 'questions', question_payload, prompt, generation, config, steps,
            lambda value: question_validator(value, snapshot))
        criteria_data = criteria_payload(snapshot, questions)
        if selection:
            used = {ref for row in questions['questions'] for ref in row.get('knowledge_ids', [])}
            relevant = [row for row in selection['knowledge'] if row['id'] in used]
            criteria_data.update(planning_sources.material_input({'knowledge': relevant}, criteria=True))
        criteria = steps['criteria']['result'] if steps['criteria']['status'] == 'complete' else run_step(
            plan_id, 'criteria', criteria_data, prompt, generation, config, steps,
            lambda value: criteria_validator(value, questions))
        result = validate_plan(assembler(questions, criteria), snapshot)
    except LLMError as exc:
        error = f'计划生成失败：{exc.category}，请检查模型设置后重试未完成步骤'
    except (ValueError, TypeError, KeyError):
        error = '计划输出格式或来源校验失败，请重试未完成步骤'
    except Exception:
        error = '计划生成或步骤保存失败，请检查模型设置后重试未完成步骤'
    if steps.get('selection', {}).get('status') == 'failed':
        error = '规划选材失败，请检查资料快照与模型工具支持后重试'
    if error:
        mark_failure('interview.plan')
    attempts = [attempt for name, task in steps.items() if name != 'selection' for attempt in task['attempts']]
    metadata = {key: attempts[-1].get(key) for key in ('model', 'finish_reason', 'usage', 'request_id')} if attempts else None
    try:
        with SessionLocal.begin() as db:
            item = db.get(InterviewPlan, plan_id)
            if item.status == 'running':
                item.steps, item.plan, item.error = copy.deepcopy(steps), result, error
                item.status = 'failed' if error else 'complete'
                item.completed_at = datetime.now(timezone.utc)
                item.response_metadata = metadata
                if metadata and metadata.get('model'):
                    item.model = metadata['model']
    except Exception:
        with SessionLocal.begin() as db:
            db.execute(update(InterviewPlan).where(
                InterviewPlan.id == plan_id, InterviewPlan.status == 'running',
            ).values(status='failed', plan=None, error='计划保存失败，请重新生成',
                     completed_at=datetime.now(timezone.utc)))


# 后台按计划 ID 读取冻结输入，执行生成并保存最终状态。
@traced('process_plan')
def process_plan(plan_id: int) -> None:
    with SessionLocal.begin() as db:
        claimed = db.execute(update(InterviewPlan).where(
            InterviewPlan.id == plan_id, InterviewPlan.status == "queued",
        ).values(status="running")).rowcount
        if not claimed:
            return
        item = db.get(InterviewPlan, plan_id)
        snapshot, prompt, generation = item.source_snapshot, item.prompt_snapshot, item.generation_config
        steps = copy.deepcopy(item.steps)
    if steps is not None:
        process_steps(plan_id, snapshot, prompt, generation, steps)
        return
    metadata = None
    request = response = config = failure = None
    try:
        config = replace(configured_llm(), endpoint=generation["endpoint"], model=generation["model"],
                         timeout=generation["timeout"], network_retries=generation["network_retries"])
        if 'template' in prompt:
            refs = (PromptSnapshot.model_validate(prompt['template']).reference(),)
        else:
            refs = ({'name': item.prompt_id, 'supplier': 'legacy', 'version': item.prompt_version,
                     'content_hash': item.prompt_hash, 'source': 'legacy'},)
        request = ChatRequest([
            {"role": "system", "content": prompt["system"]}, {"role": "user", "content": prompt["user"]},
        ], {"max_tokens": generation["max_tokens"], "temperature": generation["temperature"],
            "response_format": {"type": "json_object"}}, refs)
        response = complete(config, request)
        metadata = {"model": response.model, "finish_reason": response.finish_reason,
                    "usage": response.usage, "request_id": response.request_id}
        if response.finish_reason in {"length", "content_filter"} or response.message.get("refusal"):
            raise ValueError("incomplete or refused response")
        if not isinstance(response.content, str) or not response.content.strip():
            raise ValueError("empty response")
        result = validate_plan(parse_json_object(response.content), snapshot)
        error = None
    except LLMError as exc:
        failure = exc
        result, error = None, f"计划生成失败：{exc.category}，请检查模型设置后重新生成"
    except (ValueError, TypeError, KeyError) as exc:
        failure = exc
        result, error = None, "计划输出格式或来源校验失败，请重新生成"
    except Exception as exc:
        failure = exc
        result, error = None, "计划生成失败，请检查模型设置后重新生成"
    if error:
        record_failure(stage='interview.plan', request=request, response=response, error=failure,
                       model=config.model if config else None, secrets=(config.api_key,) if config else (),
                       context={'plan_id': plan_id, 'reason': error})
    try:
        with SessionLocal.begin() as db:
            item = db.get(InterviewPlan, plan_id)
            if item and item.status == "running":
                item.plan, item.error = result, error
                item.status = "failed" if error else "complete"
                item.completed_at = datetime.now(timezone.utc)
                item.response_metadata = metadata
                if metadata and metadata.get("model"):
                    item.model = metadata["model"]
    except Exception:
        # Never expose a plan whose successful persistence was not confirmed.
        with SessionLocal.begin() as db:
            db.execute(update(InterviewPlan).where(
                InterviewPlan.id == plan_id, InterviewPlan.status == "running",
            ).values(status="failed", plan=None, error="计划保存失败，请重新生成",
                     completed_at=datetime.now(timezone.utc)))


def interrupt_plans(db: Session) -> None:
    """服务启动时标记上次未完成的计划，事务由调用方提交。"""
    db.execute(update(InterviewPlan).where(InterviewPlan.status.in_(["queued", "running"])).values(
        status="failed", error="服务中断，计划未完成，请重新生成", completed_at=datetime.now(timezone.utc),
    ))


class GeneratePlanInput(BaseModel):
    resume_id: int = Field(gt=0)
    request_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


class RetryPlanInput(BaseModel):
    request_id: str = Field(min_length=1, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')


def reserve_retry(plan_id: int, request_id: str) -> tuple[dict, bool]:
    """登记重试请求，返回计划状态和是否需要重新调度。"""
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        item = db.get(InterviewPlan, plan_id)
        if item is None:
            raise HTTPException(404, '计划记录不存在')
        replay = db.get(InterviewPlanRequest, (item.resume_id, request_id))
        if replay:
            if replay.plan_id != plan_id:
                raise HTTPException(409, '该请求ID已用于其他计划')
            return plan_out(item), False
        if item.status != 'failed' or item.steps is None:
            raise HTTPException(409, '仅分步生成失败的计划支持局部重试，请重新生成计划')
        pending = db.scalar(select(InterviewPlan.id).where(
            InterviewPlan.resume_id == item.resume_id, InterviewPlan.status.in_(['queued', 'running'])))
        if pending:
            raise HTTPException(409, '已有计划正在生成，请等待完成')
        steps = copy.deepcopy(item.steps)
        for task in steps.values():
            if task['status'] != 'complete':
                task['status'], task['error'], task['result'] = 'queued', None, None
                for attempt in task['attempts']:
                    if attempt['status'] == 'running':
                        attempt.update(status='failed', error='interrupted')
        item.steps = steps
        item.status, item.error, item.completed_at = 'queued', None, None
        db.add(InterviewPlanRequest(resume_id=item.resume_id, request_id=request_id, plan_id=plan_id))
        return plan_out(item), True


@router.post('/{plan_id}/retry', status_code=202)
def retry_plan(plan_id: int, data: RetryPlanInput, background: BackgroundTasks):
    try:
        item, schedule = reserve_retry(plan_id, data.request_id)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, '计划重试任务保存失败，请稍后重试') from None
    if schedule:
        background.add_task(process_plan, plan_id)
    return {'plan': item, 'reused': not schedule}


@router.post("", status_code=202)
def generate_plan(data: GeneratePlanInput, background: BackgroundTasks):
    try:
        item, reused, schedule = reserve_plan(data.resume_id, data.request_id, force=True)
    except HTTPException:
        raise
    except PromptError as exc:
        logger.warning('Interview plan prompt loading failed category=%s', exc.category)
        raise HTTPException(503, f'计划提示词加载失败（{exc.category}），请检查 Phoenix 中的计划模板和 production 标签') from None
    except Exception:
        raise HTTPException(503, "计划任务保存失败，请稍后重试") from None
    if schedule:
        background.add_task(process_plan, item["id"])
    return {"plan": item, "reused": reused}


@router.get("")
def plan_status(resume_id: int):
    with SessionLocal() as db:
        resume = db.get(ResumeVersion, resume_id)
        if resume is None:
            raise HTTPException(404, "简历版本不存在")
        latest = db.scalar(select(InterviewPlan).where(
            InterviewPlan.resume_id == resume_id,
        ).order_by(InterviewPlan.id.desc()))
        retryable = bool(latest and latest.status == 'failed' and latest.steps is not None)
        try:
            source_snapshot(resume)
        except ValueError as exc:
            return {"eligible": False, "reason": str(exc), "latest": plan_out(latest) if latest else None,
                    "available": None, "retryable": retryable}
        try:
            available = valid_plan(db, resume_id, resume.content_hash)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise HTTPException(503, '无法加载规划资料，请检查知识库和能力档案') from exc
        return {"eligible": True, "reason": None, "latest": plan_out(latest) if latest else None,
                "available": plan_out(available) if available else None,
                "retryable": retryable}


@router.get("/{plan_id}")
def get_plan_status(plan_id: int):
    with SessionLocal() as db:
        item = db.get(InterviewPlan, plan_id)
        if item is None:
            raise HTTPException(404, "计划记录不存在")
        return plan_out(item)
