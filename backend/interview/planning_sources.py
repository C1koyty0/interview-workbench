"""冻结选材输入，只有服务端解析持久化标识，历史评价不进入评分输入。"""

import gzip
import hashlib
import json
import os
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session

from backend import knowledge
from backend.config import settings
from backend.llm.transport import LLMConfig
from backend.interview import planner_agent, profile


def _path(key: str) -> Path:
    if len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
        raise ValueError('bad_material_hash')
    return settings.data_dir / 'planning-sources' / (key + '.json.gz')


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def freeze(db: Session, *, persist: bool) -> dict:
    # 只保留本轮规划需要的能力摘要，原始作答、业务 ID 和历史全文留在业务库。
    observations = [{k: item[k] for k in ('name', 'summary', 'strengths', 'weaknesses',
                     'pending_points', 'resolved_points', 'evidence', 'ended_at') if k in item}
                    for item in profile.snapshot(db)]
    for item in observations:
        for key in ('strengths', 'weaknesses', 'pending_points', 'resolved_points', 'evidence'):
            item[key] = [point['summary'] for point in item.get(key, [])]
    rows = knowledge.planning_library()
    ids = [row['id'] for row in rows]
    raw = _encode(sorted(rows, key=lambda item: item['id']))
    key = hashlib.sha256(raw).hexdigest()
    path = _path(key)
    if persist and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            try:
                tmp.write(gzip.compress(raw, compresslevel=1))
                tmp.flush()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return {'version': planner_agent.VERSION, 'library': key, 'knowledge_ids': sorted(ids), 'profile': observations}


def select(config: LLMConfig, resume: dict, frozen: dict) -> dict:
    if frozen['version'] != planner_agent.VERSION:
        raise ValueError('planner_version_changed')
    raw = gzip.decompress(_path(frozen['library']).read_bytes())
    if hashlib.sha256(raw).hexdigest() != frozen['library']:
        raise ValueError('material_hash_mismatch')
    return planner_agent.select_materials(config, resume, json.loads(raw), frozen['profile'])


def material_input(selection: dict, *, criteria: bool = False) -> dict:
    materials = []
    for index, item in enumerate(selection['knowledge'], 1):
        row = {key: item[key] for key in ('domain', 'name', 'summary', 'content') if key in item}
        if 'content' in row:
            row['excerpt'] = row.pop('content')[:3000]
        if not criteria:
            row['ref'] = f'K{index}'
        materials.append(row)
    return {'materials': materials} if criteria else {'materials': materials, 'guidance': selection['guidance']}
