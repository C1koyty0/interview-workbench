"""按已有存储格式计算文本与 JSON 摘要。"""

import hashlib
import json


def text_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def json_digest(value: object, *, compact: bool = False) -> str:
    # 计划快照使用紧凑格式，提示词和追踪历史保留默认空格。
    separators = (",", ":") if compact else None
    return text_digest(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=separators))
