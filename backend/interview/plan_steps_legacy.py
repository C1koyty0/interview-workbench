"""仅供历史 v1 计划续跑，保留原有 ID 引用规则。新计划使用 plan_steps。"""

import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class StepModel(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class QuestionDimension(StepModel):
    dimension: Name


class DesignedQuestion(StepModel):
    content: Text
    dimension: Name
    source_point_refs: list[Name] = Field(min_length=1, max_length=15)


class QuestionDesign(StepModel):
    dimensions: list[QuestionDimension] = Field(min_length=1, max_length=8)
    questions: list[DesignedQuestion] = Field(min_length=4, max_length=8)


class DimensionCriteria(StepModel):
    dimension_id: Name
    scoring_criteria: Text


class CriteriaDesign(StepModel):
    dimensions: list[DimensionCriteria] = Field(min_length=1, max_length=8)


def validate_questions(value: dict, source: dict) -> dict:
    """按旧版契约检查模型返回的维度和来源引用。"""
    design = QuestionDesign.model_validate(value).model_dump()
    names = [row['dimension'] for row in design['dimensions']]
    if len(set(names)) != len(names):
        raise ValueError('duplicate_dimensions')
    if {row['dimension'] for row in design['questions']} != set(names):
        raise ValueError('dimension_coverage')
    point_ids = {point['id'] for point in source['points']}
    seen = set()
    for row in design['questions']:
        refs = row['source_point_refs']
        if len(refs) != len(set(refs)) or not set(refs) <= point_ids:
            raise ValueError('source_references')
        normalized = re.sub(r'\W+', '', row['content']).casefold()
        if normalized in seen:
            raise ValueError('duplicate_questions')
        seen.add(normalized)
    dimensions = [{**row, 'dimension_id': f'dimension_{index + 1}'}
                  for index, row in enumerate(design['dimensions'])]
    ids = {row['dimension']: row['dimension_id'] for row in dimensions}
    questions = [{**row, 'question_id': f'question_{index + 1}', 'dimension_id': ids[row['dimension']]}
                 for index, row in enumerate(design['questions'])]
    return {'dimensions': dimensions, 'questions': questions}


def criteria_input(source: dict, questions: dict) -> dict:
    refs = {ref for question in questions['questions'] for ref in question['source_point_refs']}
    return {**questions, 'points': [point for point in source['points'] if point['id'] in refs]}


def validate_criteria(value: dict, questions: dict) -> dict:
    """检查评分标准是否覆盖旧版题目中的维度 ID。"""
    result = CriteriaDesign.model_validate(value).model_dump()
    ids = [row['dimension_id'] for row in result['dimensions']]
    if len(ids) != len(set(ids)) or set(ids) != {row['dimension_id'] for row in questions['dimensions']}:
        raise ValueError('criteria_coverage')
    return result


def assemble_plan(questions: dict, criteria: dict) -> dict:
    """按旧版维度 ID 匹配评分标准，生成统一的计划结构。"""
    standards = {row['dimension_id']: row['scoring_criteria'] for row in criteria['dimensions']}
    return {
        'dimensions': [{'dimension': row['dimension'], 'scoring_criteria': standards[row['dimension_id']]}
                       for row in questions['dimensions']],
        'questions': [{key: row[key] for key in ('content', 'dimension', 'source_point_refs')}
                      for row in questions['questions']],
    }
