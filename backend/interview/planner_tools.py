"""Limit tools to the material snapshot and read history of this selection."""

from collections import Counter
from dataclasses import dataclass, field
from typing import Literal

from pydantic import Field, TypeAdapter

from backend.interview.plan_steps import Name, StepModel, Text
from backend.llm.tools import Tool
from backend.llm.tool_loop import compact_json

PAGE_SIZE = 12


class Search(StepModel):
    kind: Literal['knowledge', 'profile']
    keyword: str = Field(default='', max_length=100)
    offset: int = Field(default=0, ge=0)


class Read(StepModel):
    refs: list[Name] = Field(min_length=1, max_length=6)


class Submit(StepModel):
    knowledge_refs: list[Name] = Field(max_length=6)
    guidance: Text = Field(description='说明考察主线、拟定问题和选材依据，禁止复述画像、历史评价或临时编号')


@dataclass
class Materials:
    catalog: dict[str, list[dict]]
    records: dict[str, dict]
    read: set[str] = field(default_factory=set)


def list_materials(search: Search, materials: Materials) -> dict:
    matches = [row for row in materials.catalog[search.kind]
               if any(search.keyword.casefold() in row[key].casefold()
                      for key in ('name', 'domain', 'summary'))]
    end = search.offset + PAGE_SIZE
    return {'items': matches[search.offset:end], 'total': len(matches),
            'next_offset': end if end < len(matches) else None}


def material_detail(ref: str, row: dict) -> dict:
    if ref.startswith('k'):
        return {key: value for key, value in row.items() if key != 'id'}
    # Each profile already projects its newest observation. Keep the history local.
    detail = {key: row[key] for key in ('name', 'summary', 'ended_at') if isinstance(row.get(key), str)}
    for key in ('evidence', 'resolved_points', 'pending_points', 'strengths', 'weaknesses'):
        if key in row:
            detail[key] = [text for item in row[key]
                           if isinstance(text := item.get('summary') if isinstance(item, dict) else item, str)]
    return detail


def _read(action: Read, materials: Materials) -> dict:
    refs = set(action.refs)
    if len(refs) != len(action.refs) or not refs <= materials.records.keys():
        raise ValueError('批量查询未执行，请检查编号是否存在且唯一')
    result = {r: material_detail(r, materials.records[r]) for r in action.refs}
    if len(compact_json(result)) > 32000:
        raise ValueError('详情超出单次预算，请减少查询数量或跳过过长材料')
    materials.read.update(refs)
    return result


def _submit(action: Submit, materials: Materials) -> dict:
    refs = action.knowledge_refs
    counts = Counter(refs)
    duplicate = [ref for ref, count in counts.items() if count > 1]
    invalid = [ref for ref in counts if not ref.startswith('k') or ref not in materials.records]
    unread = [ref for ref in counts if ref not in invalid and ref not in materials.read]
    errors = []
    for label, ids in [('重复的知识编号', duplicate), ('未读取的知识编号', unread), ('无效的知识编号', invalid)]:
        if ids:
            errors.append(label + '：' + '、'.join(ids))
    # Report all categories in one round so a retry can fix every reference at once.
    if errors:
        raise ValueError('；'.join(errors))
    return {'guidance': action.guidance, 'knowledge': [materials.records[r] for r in refs]}


LIST = Tool('list_materials', '按名称、领域或摘要中的关键词分页查询目录，空关键词列出全部',
            TypeAdapter(Search), list_materials)
READ = Tool('read_materials', '用目录中的临时编号批量读取详情，可混合知识和画像',
            TypeAdapter(Read), _read)
SUBMIT = Tool('submit_selection', '提交选材方案，仅可引用已查阅的知识，允许空列表',
              TypeAdapter(Submit), _submit)
