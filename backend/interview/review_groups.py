"""将对话按主问题分组，约束单题点评和汇总可以引用的证据。"""

import copy
import json


WORKFLOW = 'main-question-v1'
PROFILE_INSTRUCTION = (
    '返回 JSON 可另含 strengths（本题明确表现出的强项）和 weaknesses（本题有明确证据的薄弱项）'
    '两个数组。每项与 evidence 同结构，包含 summary 和 source_message_ids，必须引用候选人回答。'
    '无明确证据时留空，不从待确认、未作答、拒绝披露或已澄清事项本身推断强弱。'
)


def group_questions(messages: list[dict], examination: dict) -> list[dict]:
    """依据主问题归属把追问和回答归入对应题组。"""
    groups = []
    by_id = {}
    for item in examination.get('questions', []):
        group = {key: copy.deepcopy(item[key]) for key in
                 ('dimension_id', 'objective', 'question')}
        group.update(main_question_id=item['id'], turns=[])
        groups.append(group)
        by_id[item['id']] = group
    for index, message in enumerate(messages):
        group = by_id.get(message.get('main_question_id'))
        if group is None or message.get('kind') == 'end':
            continue
        item = {**copy.deepcopy(message), 'sequence': index}
        if message['role'] == 'assistant':
            group['turns'].append({'question': item, 'answers': []})
        elif message['role'] == 'user' and group['turns']:
            group['turns'][-1]['answers'].append(item)
    return groups


def question_ids(group: dict) -> set[str]:
    return {turn['question']['question_id'] for turn in group['turns']
            if turn['question'].get('question_id')}


def active_groups(data: dict) -> list[dict]:
    """仅保留至少有一道题通过回答资格判定的题组。"""
    ids = set(data['answered_question_ids'])
    return [group for group in data['main_question_groups'] if question_ids(group) & ids]


def local_input(data: dict, group: dict) -> dict:
    """为单组点评提取对应的考察维度和对话证据。"""
    dimension = next(d for d in data['plan']['dimensions'] if d['dimension'] == group['dimension_id'])
    return {'main_question': group, 'dimension': dimension,
            'answered_question_ids': sorted(question_ids(group) & set(data['answered_question_ids'])),
            'all_answered_question_ids': data['answered_question_ids'],
            'messages': data['messages']}


def validate_local(value: dict, data: dict, group: dict) -> dict:
    """校验单题点评结构及其引用是否属于当前题组。"""
    from backend.interview.review_calls import ReviewInputConflict, ValidationFeedback

    if value.get('input_issue'):
        raise ReviewInputConflict(json.dumps(value['input_issue'], ensure_ascii=False))
    if value.get('main_question_id') != group['main_question_id']:
        raise ValidationFeedback('main_question_id 必须等于当前主问题 ' + group['main_question_id'])
    review = value.get('review')
    if not isinstance(review, str) or not review.strip() or len(review) > 16000:
        raise ValidationFeedback('review 必须是非空文本，最多16000字符')
    # Facts must be traceable to candidate statements, including later cross-group clarifications.
    sources = {m['id'] for m in data['messages'] if m['role'] == 'user'}
    result = {'main_question_id': group['main_question_id'], 'review': review.strip()}
    fields = ['evidence', 'resolved_points', 'pending_points']
    if data.get('profile_instruction'):
        fields.extend(key for key in ('strengths', 'weaknesses') if key in value)
    for field in fields:
        rows = value.get(field)
        if not isinstance(rows, list) or (field == 'evidence' and not rows):
            raise ValidationFeedback(field + ' 必须是数组，evidence 至少一项；只引用实际候选人回答')
        entries = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValidationFeedback(f'{field}[{index}] 必须是包含 summary 和 source_message_ids 的对象')
            summary, refs = row.get('summary'), row.get('source_message_ids')
            if not isinstance(summary, str) or not summary.strip() or len(summary) > 4000:
                raise ValidationFeedback(f'{field}[{index}].summary 必须是非空短文本，最多4000字符')
            if (not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or ref not in sources for ref in refs)
                    or len(set(refs)) != len(refs)):
                raise ValidationFeedback(f'{field}[{index}].source_message_ids 必须引用不重复的候选人消息 ID；'
                                         '不可引用面试官假设或不存在的消息。有效 ID：' + ', '.join(sorted(sources)))
            entries.append({'summary': summary.strip(), 'source_message_ids': refs})
        result[field] = entries
    return result


def validate_summary_references(value: dict, data: dict) -> None:
    """检查汇总中的引用能否追溯到冻结的点评输入。"""
    from backend.interview.review_calls import ReviewInputConflict, ValidationFeedback

    if value.get('input_issue'):
        raise ReviewInputConflict(json.dumps(value['input_issue'], ensure_ascii=False))
    allowed = {}
    for group in active_groups(data):
        allowed.setdefault(group['dimension_id'], set()).update(
            question_ids(group) & set(data['answered_question_ids']))
    rows = value.get('dimensions')
    if not isinstance(rows, list):
        raise ValidationFeedback('dimensions 必须为数组')
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValidationFeedback(f'dimensions[{index}] 必须为对象')
        if not isinstance(row.get('dimension'), str):
            raise ValidationFeedback(f'dimensions[{index}].dimension 必须为计划维度名称字符串')
        refs = row.get('question_ids')
        valid = allowed.get(row.get('dimension'), set())
        if not isinstance(refs, list) or any(not isinstance(ref, str) or ref not in valid for ref in refs):
            raise ValidationFeedback(f'dimensions[{index}].question_ids 只能引用该维度所属的已作答问句；有效 ID：'
                                     + ', '.join(sorted(valid)))
