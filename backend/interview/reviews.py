"""管理面试结束后的点评任务。结束时用 frozen_review 固定输入，后台通过 process_review 执行。"""

import copy
from contextvars import copy_context
import json
import math
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from threading import Thread

from fastapi import HTTPException
from sqlalchemy import select

from backend.prompts.loader import load_prompt, published
from backend.prompts.contracts import PromptSnapshot
from backend.tracing import traced
from backend.db import SessionLocal
from backend.interview.context import MAX_CONTEXT_CHARS
from backend.interview.profile import sync_session
from backend.llm.diagnostics import record_failure
from backend.llm.transport import ChatRequest, complete
from backend.models import InterviewSession
from backend.llm.structured_output import configured_llm
from backend.interview.review_groups import (
    PROFILE_INSTRUCTION, WORKFLOW, active_groups, group_questions, local_input, question_ids, validate_local, validate_summary_references,
)

TASKS = ('assessment', 'questions')
PROMPT_VERSION = 'interview-review-v1'


def frozen_review(plan: dict, messages: list[dict], context: dict | None = None,
                  prompts: dict | None = None, errors: dict | None = None) -> dict:
    """根据结束时的计划、消息和上下文创建点评快照，供后续执行和重试共用。"""
    review = {'input': {'plan': copy.deepcopy(plan), 'messages': copy.deepcopy(messages), 'context': context or {}},
            'prompt_version': PROMPT_VERSION, 'prompts': prompts,
            'prompt_errors': errors or {},
            'tasks': {name: {'status': 'failed' if name in (errors or {}) else 'queued', 'result': None,
                             'error': (errors or {}).get(name)} for name in TASKS}}
    if 'examination' in (context or {}):
        review['workflow'] = WORKFLOW
        review['profile_instruction'] = PROFILE_INSTRUCTION
        review['input']['main_question_groups'] = group_questions(messages, context['examination'])
        review['main_questions'] = {}
    return review


def public_review(review: dict | None) -> dict | None:
    """筛选可展示的点评状态和结果，避免暴露内部任务输入。"""
    if not review or 'tasks' not in review:
        return None
    tasks = {name: {key: task.get(key) for key in ('status', 'result', 'error')}
             for name, task in review['tasks'].items()}
    if review.get('workflow') == WORKFLOW:
        tasks['questions']['result'] = {'main_question_reviews': [
            {'main_question_id': group['main_question_id'], 'review': child['result']['review']}
            for group in review['input']['main_question_groups']
            if not review.get('eligibility_recheck')
            and (child := review.get('main_questions', {}).get(group['main_question_id'], {})).get('status') == 'complete']}
    return {'tasks': tasks}


def answered_questions(data: dict) -> set[str]:
    """优先使用已冻结的题目 ID，旧记录按问题后是否紧跟用户消息推断。"""
    if 'answered_question_ids' in data:
        return set(data['answered_question_ids'])
    messages = data['messages']
    return {item['question_id'] for index, item in enumerate(messages)
            if item['role'] == 'assistant' and item.get('question_id')
            and index + 1 < len(messages) and messages[index + 1]['role'] == 'user'}


def text(value, path: str = 'review') -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 16000:
        raise ValueError(path + ': 必须是非空文本，最多16000字符')
    return value.strip()


def check_coverage(rows, key: str, expected: set[str], path: str) -> None:
    """按指定字段核对结果集合，防止引用重复、遗漏或越界。"""
    if not isinstance(rows, list):
        raise ValueError(path + ': 必须为数组')
    found = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get(key), str):
            raise ValueError(f'{path}[{index}].{key}: 必须为字符串')
        found.append(row[key])
    missing, extra = sorted(expected - set(found)), sorted(set(found) - expected)
    duplicates = sorted({value for value in found if found.count(value) > 1})
    if missing or extra or duplicates:
        raise ValueError(path + ': 引用覆盖不符；' + json.dumps({
            'missing': missing, 'extra': extra, 'duplicates': duplicates}, ensure_ascii=False))


def validate_result(name: str, value: dict, data: dict) -> dict:
    """按任务类型校验点评内容和证据覆盖范围。"""
    from backend.interview.review_calls import ReviewInputConflict
    if value.get('input_issue'):
        raise ReviewInputConflict(json.dumps(value['input_issue'], ensure_ascii=False))
    ids = answered_questions(data)
    if name == 'questions':
        rows = value.get('question_reviews')
        check_coverage(rows, 'question_id', ids, 'question_reviews')
        result = []
        for index, row in enumerate(rows):
            qid = row.get('question_id')
            result.append({'question_id': qid, 'review': text(row.get('review'), f'question_reviews[{index}].review')})
        return {'question_reviews': result}
    names = {row['dimension'] for row in data['plan']['dimensions']}
    rows = value.get('dimensions')
    check_coverage(rows, 'dimension', names, 'dimensions')
    scores, result = [], []
    for index, row in enumerate(rows):
        dimension = row.get('dimension')
        refs = row.get('question_ids')
        if not isinstance(refs, list):
            raise ValueError(f'dimensions[{index}].question_ids: 必须为问题ID数组')
        if any(not isinstance(qid, str) or qid not in ids for qid in refs) or len(set(refs)) != len(refs):
            raise ValueError(f'dimensions[{index}].question_ids: 必须为不重复的有效已作答问题ID；有效引用：'
                             + json.dumps(sorted(ids), ensure_ascii=False))
        score = row.get('score')
        if refs:
            if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 10:
                raise ValueError(f'dimensions[{index}].score: 有证据时必须为0–10有限数字，不能是布尔值')
            scores.append(score)
            result.append({'dimension': dimension, 'score': score, 'review': text(row.get('review'), f'dimensions[{index}].review'),
                           'assessed': True})
        else:
            if score is not None or row.get('review') not in (None, ''):
                raise ValueError(f'dimensions[{index}]: 无证据时score和review必须为null，不作能力评价')
            result.append({'dimension': dimension, 'score': None, 'review': None, 'assessed': False})
    return {'overall_review': text(value.get('overall_review'), 'overall_review'), 'dimensions': result,
            'overall_score': sum(scores) / len(scores) if scores else None,
            'score_reason': None if scores else '没有足够的已作答考察证据'}


def request_for(name: str, data: dict) -> ChatRequest:
    template = data.get('_prompt')
    if template is None:
        prompt = published('interview-assessment' if name == 'assessment' else 'interview-question-review')
        prompt = prompt.model_copy(update={'supplier': 'legacy', 'source': 'legacy', 'version': PROMPT_VERSION})
    else:
        prompt = PromptSnapshot.model_validate(template)
    clean_data = {key: value for key, value in data.items() if key != '_prompt'}
    payload = json.dumps({**clean_data, 'answered_question_ids': sorted(answered_questions(data))}, ensure_ascii=False)
    messages = prompt.render({'payload': payload})
    if sum(len(m['content']) for m in messages) > MAX_CONTEXT_CHARS:
        raise ValueError('context_budget')
    return ChatRequest(messages,
                       {'response_format': {'type': 'json_object'}, 'temperature': 0.2, 'max_tokens': 8000}, (prompt.reference(),))


def aggregate(item: InterviewSession, review: dict) -> None:
    """根据子任务状态更新会话的点评状态和结果。"""
    states = [task['status'] for task in review['tasks'].values()]
    item.review = review
    item.review_status = ('complete' if all(s == 'complete' for s in states) else
                          'running' if any(s in {'running', 'queued'} for s in states) else 'failed')
    item.review_reason = 'partial_failure' if item.review_status == 'failed' else None


def update_grouped_review(session_id: str, update) -> dict:
    """在写事务中读取最新快照，调用 update(review) 原地修改后重新汇总。"""
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        item = db.get(InterviewSession, session_id)
        review = copy.deepcopy(item.review)
        update(review)
        aggregate(item, review)
        sync_session(db, item)
        return review


def grouped_request(template: dict, payload: dict, config, *, instruction: str = "") -> ChatRequest:
    from backend.interview.model import turn_parameters
    prompt = PromptSnapshot.model_validate(template)
    messages = prompt.render({'payload': json.dumps(payload, ensure_ascii=False)})
    if instruction:
        messages[0]['content'] += '\n' + instruction
    if len(json.dumps(messages, ensure_ascii=False)) > MAX_CONTEXT_CHARS:
        raise ValueError('context_budget')
    return ChatRequest(messages, {'response_format': {'type': 'json_object'}, 'temperature': 0.2,
                                 'max_tokens': 16384, **turn_parameters(config)}, (prompt.reference(),))


def review_error(exc: Exception) -> str:
    from backend.interview.review_calls import ReviewInputConflict
    if isinstance(exc, ReviewInputConflict) or getattr(exc, 'category', None) == 'input_conflict':
        return '点评资格或证据存在冲突，请核对后重试；未生成占位评价'
    if str(exc) == 'context_budget' or getattr(exc, 'category', None) == 'context_budget':
        return '对话超过点评上下文预算，请调整上下文策略后重试'
    return '点评失败，请检查模型设置后重试'


# 执行一个主问题组的点评，记录结果或失败信息。
@traced('review_main_question')
def run_main_question(session_id: str, data: dict, group: dict, child: dict, template: dict, config) -> None:
    from backend.interview.review_calls import call_review
    gid = group['main_question_id']

    def save_repair(state):
        update_grouped_review(session_id, lambda review: review['main_questions'][gid].update(repair=state))

    try:
        request = grouped_request(template, local_input(data, group), config,
                                  instruction=data.get('profile_instruction', ''))
        result, response = call_review(config, request, lambda value: validate_local(value, data, group),
                                       context={'session_id': session_id, 'main_question_id': gid},
                                       previous_attempt=child.get('repair'), on_failure=save_repair,
                                       complete_fn=complete)
        saved = {'status': 'complete', 'result': result, 'error': None, 'model': config.model,
                 'response_model': response.model, 'prompt_version': template['version']}
    except Exception as exc:
        saved = {'status': 'failed', 'result': None, 'error': review_error(exc)}
        if getattr(exc, 'category', None) == 'input_conflict':
            update_grouped_review(session_id, lambda review: review.update(eligibility_conflict=True))
    update_grouped_review(session_id, lambda review: review['main_questions'][gid].update(saved))


def process_grouped_review(session_id: str, review: dict, names: list[str]) -> None:
    """协调分题点评和依赖分题结果的汇总任务。"""
    from backend.interview.review_calls import call_review
    prompts = dict(review.get('prompts') or {})
    try:
        for key, name in (('questions', 'interview-main-question-review'),
                          ('assessment', 'interview-review-summary'), ('eligibility', 'interview-review-eligibility')):
            if key not in prompts:
                prompts[key] = load_prompt(name).model_dump(mode='json')
        update_grouped_review(session_id, lambda current: current.update(prompts=prompts))
        config = replace(configured_llm(), timeout=240)
        # 知识点关联只供本地归档，评审仍只看本场内容。
        data = copy.deepcopy(review['input'])
        for owner in (data['plan'], data['context']['examination']):
            for question in owner.get('questions', []):
                question.pop('knowledge_ids', None)
        if 'answered_question_ids' not in data:
            from backend.interview.eligibility import classify_evidence
            def save_eligibility_repair(state):
                update_grouped_review(session_id, lambda current: current.update(eligibility_repair=state))
            ids = classify_evidence(data, config, prompts['eligibility'],
                previous_attempt=review.get('eligibility_repair'), on_failure=save_eligibility_repair)
            review = update_grouped_review(session_id, lambda current: current['input'].update(answered_question_ids=ids))
            data['answered_question_ids'] = ids
        groups = active_groups(data)

        def initialize(current):
            active = {group['main_question_id'] for group in groups}
            for gid in list(current['main_questions']):
                if gid not in active:
                    del current['main_questions'][gid]
            for group in groups:
                ids = sorted(question_ids(group) & set(data['answered_question_ids']))
                gid = group['main_question_id']
                child = current['main_questions'].get(gid)
                if child and child.get('answered_question_ids') != ids:
                    del current['main_questions'][gid]
                child = current['main_questions'].setdefault(gid,
                    {'status': 'queued', 'result': None, 'error': None})
                child['answered_question_ids'] = ids
                if child['status'] != 'complete':
                    child.update(status='running', error=None)
            current.pop('eligibility_recheck', None)
        review = update_grouped_review(session_id, initialize)
        pending = [g for g in groups if review['main_questions'][g['main_question_id']]['status'] != 'complete']
        local_data = {**data, 'profile_instruction': review.get('profile_instruction')}
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(copy_context().run, run_main_question, session_id, local_data, group,
                                   review['main_questions'][group['main_question_id']], prompts['questions'], config)
                       for group in pending]
            for future in futures:
                future.result()
        review = update_grouped_review(session_id, lambda current: None)
        failed = any(review['main_questions'][g['main_question_id']]['status'] != 'complete' for g in groups)
        if failed:
            def dependency_failure(current):
                current['tasks']['questions'].update(status='failed', error='部分主问题点评失败，成功部分已保留，请重试')
                if current['tasks']['assessment']['status'] != 'complete':
                    current['tasks']['assessment'].update(status='failed', error='等待主问题点评完成后生成整体评价')
            update_grouped_review(session_id, dependency_failure)
            return
        local_results = [review['main_questions'][g['main_question_id']]['result'] for g in groups]
        update_grouped_review(session_id, lambda current: current['tasks']['questions'].update(
            status='complete', error=None, result={'main_question_reviews': [
                {'main_question_id': result['main_question_id'], 'review': result['review']} for result in local_results]},
            prompt_version=prompts['questions']['version']))
        if 'assessment' not in names:
            return
        if not groups:
            result = {'overall_review': '本场未形成可评估的实质作答证据。', 'overall_score': None,
                      'score_reason': '没有足够的已作答考察证据',
                      'dimensions': [{'dimension': d['dimension'], 'score': None, 'review': None, 'assessed': False}
                                     for d in data['plan']['dimensions']]}
            response = None
        else:
            payload = {**data, 'main_question_reviews': local_results}
            request = grouped_request(prompts['assessment'], payload, config)

            def validate(value):
                validate_summary_references(value, data)
                return validate_result('assessment', value, data)

            def save_repair(state):
                update_grouped_review(session_id, lambda current: current['tasks']['assessment'].update(repair=state))
            result, response = call_review(config, request, validate,
                context={'session_id': session_id, 'task': 'assessment'},
                previous_attempt=review['tasks']['assessment'].get('repair'), on_failure=save_repair, complete_fn=complete)
        update_grouped_review(session_id, lambda current: current['tasks']['assessment'].update(
            status='complete', result=result, error=None, model=config.model,
            response_model=response.model if response else None, prompt_version=prompts['assessment']['version']))
    except Exception as exc:
        def fail(current):
            if getattr(exc, 'category', None) == 'input_conflict':
                current['eligibility_conflict'] = True
            for name in names:
                if current['tasks'][name]['status'] != 'complete':
                    current['tasks'][name].update(status='failed', error=review_error(exc))
        update_grouped_review(session_id, fail)


# 执行独立点评子任务并保存该任务的结果。
@traced('run_child')
def run_child(session_id: str, name: str, data: dict, config) -> None:
    from backend.interview.review_calls import call_review
    request = response = None
    try:
        request = request_for(name, data)
        with SessionLocal() as db:
            previous = (db.get(InterviewSession, session_id).review['tasks'][name].get('repair'))
        def save_repair(state):
            update_grouped_review(session_id, lambda current: current['tasks'][name].update(repair=state))
        result, response = call_review(config, request, lambda value: validate_result(name, value, data),
            context={'session_id': session_id, 'task': name}, previous_attempt=previous,
            on_failure=save_repair, complete_fn=complete)
        error = None
    except Exception as exc:
        record_failure(stage='interview.review', request=request, response=response, error=exc,
                       model=config.model if config else None,
                       secrets=(config.api_key,) if config else (),
                       context={'session_id': session_id, 'task': name})
        result = None
        error = review_error(exc)
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        item = db.get(InterviewSession, session_id)
        review = copy.deepcopy(item.review)
        review['tasks'][name].update(status='failed' if error else 'complete', result=result, error=error,
                                     model=config.model if config else None,
                                     response_model=response.model if not error else None,
                                     prompt_version=(data.get('_prompt') or {}).get('version', PROMPT_VERSION))
        aggregate(item, review)


# 领取指定会话中排队的点评任务，已离开排队状态时直接返回。
@traced('process_review')
def process_review(session_id: str) -> None:
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        item = db.get(InterviewSession, session_id)
        if not item or item.review_status != 'queued' or not item.review:
            return
        review = copy.deepcopy(item.review)
        names = [name for name, task in review['tasks'].items() if task['status'] == 'queued']
        for name in names:
            review['tasks'][name]['status'] = 'running'
        aggregate(item, review)
        data = review['input']
    if review.get('workflow') == WORKFLOW:
        process_grouped_review(session_id, review, names)
        return
    prompts = dict(review.get('prompts') or {})
    for name in names:
        if name not in prompts:
            prompt_name = 'interview-assessment' if name == 'assessment' else 'interview-question-review'
            if 'examination' in data.get('context', {}):
                prompt_name = 'interview-agent-assessment' if name == 'assessment' else 'interview-agent-question-review'
            try:
                if review.get('prompts') is None:
                    prompt = published(prompt_name).model_copy(update={
                        'supplier': 'legacy', 'source': 'legacy', 'version': review.get('prompt_version', PROMPT_VERSION)})
                else:
                    prompt = load_prompt(prompt_name)
                prompts[name] = prompt.model_dump(mode='json')
            except Exception:
                with SessionLocal.begin() as db:
                    item = db.get(InterviewSession, session_id)
                    current = copy.deepcopy(item.review)
                    current['tasks'][name].update(status='failed', error='点评提示词加载失败，请检查 Phoenix 后重试')
                    aggregate(item, current)
    with SessionLocal.begin() as db:
        item = db.get(InterviewSession, session_id)
        current = copy.deepcopy(item.review)
        current['prompts'] = prompts
        aggregate(item, current)
    names = [name for name in names if name in prompts]
    try:
        config = configured_llm()
    except Exception:
        config = None
    if 'examination' in data.get('context', {}) and 'answered_question_ids' not in data:
        from backend.interview.eligibility import classify_evidence
        try:
            template = prompts.get('eligibility') or load_prompt('interview-review-eligibility').model_dump(mode='json')
            ids = classify_evidence(data, config, template)
            with SessionLocal.begin() as db:
                item = db.get(InterviewSession, session_id)
                current = copy.deepcopy(item.review)
                current['input']['answered_question_ids'] = ids
                current['prompts']['eligibility'] = template
                item.review = current
            data = {**data, 'answered_question_ids': ids}
        except Exception:
            with SessionLocal.begin() as db:
                item = db.get(InterviewSession, session_id)
                current = copy.deepcopy(item.review)
                for name in names:
                    current['tasks'][name].update(status='failed', error='作答证据核对失败，请重试点评')
                aggregate(item, current)
            return
    # Both tasks use the same frozen input and model configuration for this attempt.
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(copy_context().run, run_child, session_id, name, {**data, '_prompt': prompts[name]}, config) for name in names]
        for future in futures:
            future.result()


def dispatch_reviews() -> None:
    with SessionLocal() as db:
        ids = list(db.scalars(select(InterviewSession.id).where(InterviewSession.review_status == 'queued')))
    for session_id in ids:
        Thread(target=process_review, args=(session_id,), daemon=True, name='interview-review').start()


def retry_review(session_id: str) -> None:
    """将可重试的失败任务重新入队，保留已完成的结果。"""
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        item = db.get(InterviewSession, session_id)
        if item is None:
            raise HTTPException(404, '面试记录不存在')
        if item.status != 'ended' or item.review_status == 'skipped' or not item.review:
            raise HTTPException(409, '本场面试没有可重试的点评')
        if item.review_status != 'failed':
            return
        review = copy.deepcopy(item.review)
        if review.get('workflow') == WORKFLOW and review.pop('eligibility_conflict', False):
            review['input'].pop('answered_question_ids', None)
            review.pop('eligibility_repair', None)
            review['eligibility_recheck'] = True
            for task in review['tasks'].values():
                task.update(status='queued', result=None, error=None)
                task.pop('repair', None)
        for task in review['tasks'].values():
            if task['status'] == 'failed':
                task.update(status='queued', error=None)
        item.review, item.review_status, item.review_reason = review, 'queued', None
        sync_session(db, item)
